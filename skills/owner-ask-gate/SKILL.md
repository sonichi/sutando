---
name: owner-ask-gate
description: "Two gates on how the owner is asked. Result gate, off until OWNER_ASK_GATE=on: a result for the owner's DM must carry one `owner-ask:` line (none, card <id>, link, none-possible <reason>), so the owner is asked by a card or one link, never to type, forward or switch apps. Card gate, on: ask-owner.py refuses a card whose form breaks the asking rules (too long, or a pull-request card without what was changed, a recommendation, the merge wording or when users get it) and prints what to change. Both run inside the sender; nothing to invoke."
user-invocable: false
---

# owner-ask-gate

An agent's message to its owner should not hand the owner work: a line to type, a file to forward,
another app or room to go to, a "tell me when done", or several asks at once. Anything needed from
the owner arrives as a one-tap question card, recommendation first, or as one link, and the agent
detects completion itself. This skill declares a `result_gate` (skills/MANIFEST.md);
`src/result_publish.py` runs `check(path, text)` before it publishes a task's result.

## Design

Declarative. Whether a body asks the owner for manual work is a language judgment, the repo has no
model-judge helper for result gates, and prose matching is not an acceptable stand-in. So the gate
reads no prose: the author declares the answer on one line, and the gate checks the line exists.

## Off by default

The skill ships with every checkout, so the gate is off until a computer turns it on: set
`OWNER_ASK_GATE=on` in the checkout's `.env` or the environment. While it is off nothing is refused,
and a valid `owner-ask:` line is still removed from the delivered body, so agents can start writing it
first. Turn it on once that computer's agents write the line.

## What is refused

With the gate on: exit 4, nothing published, when the task is the owner's (`access_tier` owner or absent, attested
header `channel_kind: dm`, not cron, card click or playbook), the body does not lead with a skip
marker (`[no-send]`, `[REPLIED]`, `[deduped:]`), and it has not exactly one valid line:

- `owner-ask: none` nothing is asked of the owner (a report, answer or explanation)
- `owner-ask: card <question_id>` a question card was posted (`room.question.ask`)
- `owner-ask: link` one link, nothing to type; the agent detects completion itself
- `owner-ask: none-possible <reason>` neither works; the reason is logged, not refused

A proactive result (`proactive-*.txt`) that an agent publishes through `src/result_publish.py` is gated
the same way when it is addressed to the owner: no `.to-<channel>` tag, not `proactive-about-<task>`,
and no `[channel:]` or `[thread:]` line. The manifest asks for these with `"result_gate_results":
["task", "proactive"]`; a gate that does not list `proactive` never sees one. A script that publishes a
machine-written notice through the CLI passes `--machine-notice`, which skips proactive gates; scripts
that write the file directly never reach a gate.

A malformed or repeated `owner-ask:` line is refused. Valid lines are removed from every task's
published body, gated or not. Room replies to other people and agents are never gated.

## Config

Manifest `config`: `OWNER_ASK_GATE` (`off`; `on` enables; environment or `.env` wins) and `OWNER_ASK_ACCEPTED` (the accepted
kinds). Install with `bash skills/install.sh`; the engine finds the declaration on the next publish.

## The card gate

The result gate above checks that a reply says whether it asks the owner for anything. This one
checks the card itself. The skill also declares an `owner_question_gate` (skills/MANIFEST.md):
`scripts/ask-owner.py` calls `scripts/owner_card_gate.py` before it sends or records a question. A
card that breaks a rule is refused, exit 3, nothing sent or recorded, with one line per broken rule
that says what to change, and the title of the rules page. There is no override: fix the card.

A card that passes starts its context like this, then a blank line, then the state and the risk:

```
What was changed: the benchmark script, which times and grades answers.
- `scripts/example_bench.py`: a test case can now set a time limit. A slower answer fails.
- Docs and tests for it.
```

It reads the text the owner would see and what the sender declared, and it matches fixed forms only
(a link, a line's opening words, a required sentence), never the meaning of prose.

| Rule | Applies to | The check |
|---|---|---|
| Short enough to answer in one read | every ask | words in the question, context, reason and choices, at most `OWNER_CARD_MAX_WORDS`, plus `OWNER_CARD_WORDS_PER_FURTHER_PR` for each further pull request on a card that gives `--work-together` |
| Two or three buttons | every ask | at most `OWNER_CARD_MAX_BUTTONS` choices, Approve included |
| The recommendation comes first, with the reason | a card that links a pull request, or `--kind merge` | `--default` and `--reason` are given; Approve is always shown first |
| It says what was changed | a card that links a pull request | the first line of `--context` starts with `OWNER_CARD_CHANGED_PREFIX` (bold or plain, any case, a list marker allowed), has at least `OWNER_CARD_CHANGED_MIN_WORDS` words and is not only the question's words |
| It names the main files changed | a card that links a pull request | that line and the lines under it, up to the first blank line, name at least one file: in plain text a name or path that ends in an extension (`scripts/foo.py`, `foo.py`), in backticks any single token (`Makefile`, `src/sync`); "and/or" and a link are not files (`OWNER_CARD_CHANGED_FILES`, `on`) |
| One decision per card | a card that links pull requests | one pull request, unless `--work-together '<why, and the order>'` |
| Approve covers this version, or a newer one with the same changes | a merge ask | `--default` contains `OWNER_CARD_MERGE_APPROVE`; more words may follow it in place of the full stop, and case, spacing, apostrophe style and "pull request's" for "PR's" do not matter |
| It says when users get the change | a merge ask | `--users-get-it` is given |
| A test-site merge does not need the owner | a merge ask | `--users-get-it` equal to `OWNER_CARD_TEST_SITE_ONLY` is refused |
| The link, with the version | a merge ask | a pull-request link, and a commit id: 7 to 40 hex characters with at least one digit and one letter, so a date is not one |
| The agent that will act sends the card | a merge ask | `--acts-on-answer self` |

A merge ask is what `--kind merge` says. Without `--kind`, a card is read as a merge ask only when
it links a pull request and its question (not its context) says merge, merges, merged or merging; a
card that asks to approve a pull request, or that mentions a merge only in its context, is not one.
`--kind other` says a card is not a merge ask, for a question such as undoing a merge.

`--users-get-it` and `--work-together` are shown to the owner as the last lines of the context, and
count toward the length.

Not checked, because code cannot judge them: whether the owner needs to be asked at all, whether
someone has already asked, whether the pull request is approved and green, whether the example can
happen, what could go wrong and how to undo it, whether the what-was-changed lines are true, clear
or name the right files, one line per file,
whether a merge really reaches only the test site, a pull request named by number without a link,
and a card with a single button. A question sent some other way than `ask-owner.py` is not seen.

Config: `OWNER_CARD_GATE` (`on`; `off` disables), `OWNER_CARD_RULES_PAGE` (the title the refusal
names; set it to your own page's title), `OWNER_CARD_RECOMMENDATION_SCOPE` (`pull-request`; `all`
asks every card with choices for a recommendation), and the limits and wording named in the table.
A limit that is not a number holds every question (exit 4) until it is fixed.

## Limits

Not covered: a message to the owner in a shared room, and a proactive result that names a destination,
a task or a thread. The gate checks that the author decided, not that the decision is true. A missing
task file or unreadable header publishes unchanged.
