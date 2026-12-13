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
A question or --context that mentions a flaky test in prose (a path such as
scripts/flaky-to-author.py is not a mention) is refused with exit 3 and nothing sent: a flaky test
goes to its author, through scripts/flaky-to-author.py, not to the owner. Callers that pass the
exit code on see 3. The exception names every flake as a line `flaky: OWNER/NAME#N FILE::SCENARIO`
(flaky-to-author.py prints it; the scenario runs to the end of the line); each cited issue must be that flake's open, assigned tracker by
its flaky key (src/flaky_key.py), no other scenario of a cited file (its titles read from
GitHub) and no test file or `test_*` name outside those lines may be named, and every Actions run
cited must be recorded on one of the trackers.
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
from flaky_key import all_runs, key_matches, parse_cites, read_key, scenario_titles
from skill_roots import declared
from util_paths import host_label

RECORDS = "ask-owner"
# A line that starts a listed choice: "1." "2)" "A)" "(b)" "Option A:".
_CHOICE = re.compile(r"^\s*(?:\(?(?:\d{1,2}|[A-Za-z])[.)]|option\s+\w+\s*[:.)-])\s+\S", re.I)

_FLAKY = re.compile(r"(?<![\w./-])flak(?:y|ey|e|es|ed|iness)(?![\w-]|[./]\w)", re.I)
# What names a test outside a cite line: a test file path, or a Python test function.
_TEST_PATH = re.compile(r"(?<![\w./-])[\w./-]*test[\w./-]*\.(?:py|ts|tsx|js|mjs|cjs|sh)(?![\w-])", re.I)
_TEST_NAME = re.compile(r"(?<![\w./-])test_\w+")
FLAKY_FIX = ("python3 scripts/flaky-to-author.py --repo <owner/name> --test-file <path> "
             "--scenario <name> --run <url>")


def mentions_flaky(*texts) -> bool:
    """A flaky-test word in prose; one inside a path or file name (flaky-to-author.py) is not."""
    return any(_FLAKY.search(t or "") for t in texts)


def gh_json(path: str):
    """GitHub's answer for one API path; raises when GitHub cannot say."""
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"gh rc={p.returncode} {p.stderr.strip()[:120]}")
    return json.loads(p.stdout)


def gh_text(path: str) -> str:
    """A file's raw text from GitHub; raises when GitHub cannot say."""
    p = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw", path],
                       capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"gh rc={p.returncode} {p.stderr.strip()[:120]}")
    return p.stdout


def tracker_problem(cite: dict) -> "tuple[str, dict]":
    """(why the cited issue is not this flake's open, assigned tracker or "", the issue)."""
    issue = gh_json(f"repos/{cite['repo']}/issues/{cite['number']}")
    if "pull_request" in issue:
        return "is a pull request", issue
    if issue.get("state") != "open":
        return "is not open", issue
    if not [a for a in issue.get("assignees") or [] if (a or {}).get("login")]:
        return "has no assignee", issue
    key = read_key(issue.get("body") or "")
    if key is None:
        return "is not a flaky-to-author tracker (no flaky key)", issue
    if not key_matches(key, cite["repo"], cite["file"], cite["scenario"]):
        return f"tracks {key['file']}::{key['scenario']}, not {cite['file']}::{cite['scenario']}", issue
    return "", issue


def _prose(text: str, cites: list) -> str:
    for c in cites:
        text = text.replace(c["line"], "")
    return text


def _names_title(prose: str, title: str) -> bool:
    # A title under 4 characters reads as ordinary prose, so only a quoted one counts.
    if len(title) < 4:
        return any(f"{q}{title}{q}" in prose for q in "'\"`")
    return re.search(rf"(?<!\w){re.escape(title)}(?!\w)", prose, re.I) is not None


def uncited_siblings(text: str, cites: list) -> list:
    """A problem per other scenario of a cited file that the prose names: that file's scenario
    list, read from GitHub, is the source of truth, not a scan of the prose for test-like words."""
    prose, out = _prose(text, cites), []
    for repo, file in dict.fromkeys((c["repo"], c["file"]) for c in cites):
        cited = {c["scenario"] for c in cites if (c["repo"], c["file"]) == (repo, file)}
        try:
            titles = scenario_titles(gh_text(f"repos/{repo}/contents/{file}"))
        except Exception as e:  # noqa: BLE001 — an unread file refuses, it never passes
            out.append(f"{file} could not be read ({type(e).__name__})")
            continue
        named = [t for t in titles if t not in cited and _names_title(prose, t)]
        if named:
            out.append(f"it names {', '.join(named[:3])} in {file}, which no flaky line covers")
    return out


def undeclared_tests(text: str, cites: list) -> list:
    """Tests the text names outside its cite lines that no cite line names."""
    prose = _prose(text, cites)
    files = {c["file"] for c in cites}
    names = {c["scenario"] for c in cites}
    out = [m for m in _TEST_PATH.findall(prose) if m not in files]
    out += [m for m in _TEST_NAME.findall(prose) if m not in names]
    return list(dict.fromkeys(out))


def flaky_refusal(question: str, context) -> str:
    """Why this flaky-test question may not go to the owner, or "" when it may: every flake it is
    about is named by a cite line whose issue is that flake's open, assigned tracker."""
    if not mentions_flaky(question, context):
        return ""
    text = f"{question or ''}\n{context or ''}"
    cites = parse_cites(text)
    problems = []
    if not cites:
        problems.append("the question names no flake as a line "
                        "`flaky: OWNER/NAME#N FILE::SCENARIO`")
    loose = undeclared_tests(text, cites)
    if loose:
        problems.append(f"it names {', '.join(loose[:3])}, which no flaky line covers")
    trackers = []
    for c in cites:
        try:
            why, issue = tracker_problem(c)
        except Exception as e:  # noqa: BLE001 — an unanswered check refuses, it never passes
            why, issue = f"could not be checked ({type(e).__name__})", None
        if why:
            problems.append(f"{c['repo']}#{c['number']} {why}")
        else:
            trackers.append((c, issue))
    if not problems:
        problems += uncited_siblings(text, cites)
    if not problems:
        problems += _unrecorded_runs(text, trackers)
    if not problems:
        return ""
    return (f"ask-owner: a flaky test goes to its author, not to the owner, and "
            f"{'; '.join(problems)}. Run {FLAKY_FIX} for each flake; it files or finds the issue "
            "assigned to the author, prints the ask for their agent and the `flaky:` line to cite. "
            "Ask the owner only with every flake cited that way. Nothing was sent.")


def _unrecorded_runs(text: str, trackers: list) -> list:
    """A problem per Actions run the text cites that none of its trackers records."""
    asked = all_runs(text)
    if not asked:
        return []
    seen = []
    for c, issue in trackers:
        try:
            comments = gh_json(f"repos/{c['repo']}/issues/{c['number']}/comments?per_page=100")
        except Exception as e:  # noqa: BLE001
            return [f"{c['repo']}#{c['number']} could not be checked ({type(e).__name__})"]
        seen += all_runs("\n".join([issue.get("body") or ""] +
                                   [(x or {}).get("body") or "" for x in comments or []]))
    missing = [r for r in asked if r.lower() not in {x.lower() for x in seen}]
    return [f"no cited tracker records the run {missing[0]}"] if missing else []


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
