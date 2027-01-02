---
name: owner-ask-gate
description: "Two gates on how the owner is asked, each off until a computer turns it on. Result gate (OWNER_ASK_GATE=on): a result for the owner's DM must carry one `owner-ask:` line (none, card <id>, link, none-possible <reason>), so the owner is asked by a card or one link, never to type, forward or switch apps. Card gate (OWNER_CARD_GATE=on): ask-owner.py lints the shape of a card that links a pull request (what was changed and in which files, a recommendation, the merge wording, each version, when users get it) and prints what to change. Both run inside the sender; nothing to invoke."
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
looks at the card itself. The skill also declares an `owner_question_gate` (skills/MANIFEST.md):
`scripts/ask-owner.py` calls `scripts/owner_card_gate.py` before it sends or records a question.

**It is off by default.** The rules below are one workspace's way of asking, not every install's
policy. A computer turns it on with `OWNER_CARD_GATE=on` in the checkout's `.env` or the
environment (CLI > env > `.env` > this manifest, as for every skill config key), and sets
`OWNER_CARD_RULES_PAGE` to the title of its own rules page there. While it is off nothing is
refused, warned about or printed.

**It is a lint on a card's shape, not a security or authority check.** It reads the text the owner
would see and what the sender declared. It cannot tell whether the changes, the versions or the
approvals are real, who has authority to merge, or whether a card should exist at all; a sender that
declares `--kind other` skips the merge rules on its own word. Nothing here grants or removes
permission to act: a card that is refused, or not needed, leaves every other gate as it was.

With it on, a card that breaks a rule marked "refused" is not sent or recorded (exit 3), with one
line per broken rule that says what to change, and the title of the rules page. There is no
override: fix the card.

| Rule | Applies to | The check | Outcome |
|---|---|---|---|
| Short enough to answer in one read | a card that links a pull request, or a merge ask | at most `OWNER_CARD_MAX_WORDS` words in the question, context, reason and choices; a merge card with `--work-together` gets `OWNER_CARD_WORDS_PER_FURTHER_PR` more for each further pull request | refused |
| The same | any other question | the same count | sent, with a one-line warning on stderr |
| No more buttons than can be shown | every ask | at most `OWNER_CARD_MAX_BUTTONS` choices, Approve included | refused |
| The recommendation comes first, with the reason | a card that links a pull request, or a merge ask | `--default` and `--reason` are given; Approve is always shown first | refused |
| It says what was changed, and in which files | a card that links a pull request | the first line of `--context` starts with `OWNER_CARD_CHANGED_PREFIX` (bold or plain, any case, a list marker allowed) and says something; that line and the lines under it, up to the first blank line, name at least one file | refused |
| It says what changes, for the owner and in the code | a card read as a merge ask, without `--kind` | `--changes`, `--code` and `--code-short` are given. With `--kind merge`, `ask-owner.py` itself refuses a card without them, even while this gate is off. Only their form is checked | refused |
| One decision per card | a merge ask | one pull request linked, unless `--work-together '<why, and the order>'` | refused |
| Approve covers this version, or a newer one with the same changes | a merge ask | `--default` starts with `OWNER_CARD_MERGE_APPROVE`; then nothing, ", and …", or a further sentence. Case, spacing, the closing full stop, apostrophe style and "pull request's" for "PR's" do not matter | refused |
| It says when users get the change | a merge ask | `--users-get-it` is given | refused |
| A test-site-only merge does not need the owner's card | a merge ask | `--users-get-it` exactly `OWNER_CARD_TEST_SITE_ONLY`. When the owner is needed anyway, say why in the same value (`test site only; it changes who can sign in`) and the card goes | refused |
| Each link, with its version | a merge ask | every linked pull request has a commit id right after one of its links (`<link> at 1a2b3c4`, `<link>@1a2b3c4`, `<link>/commits/1a2b3c4`): 7 to 40 hex characters with a digit and a letter | refused |
| The agent that will act sends the card | a merge ask | `--acts-on-answer self` | refused |

A merge card is sent like this. The apps show the question and the line above the buttons, and fold the rest:

```bash
python3 scripts/ask-owner.py "<question>" --kind merge --pr <link> \
  --changes "so that <after>, instead of <before>" \
  --code "<part>: <before> -> <after>" --code-short "<the main parts>" \
  --context "What was changed: …" \
  --default "<OWNER_CARD_MERGE_APPROVE>" --reason "<one clause>" \
  --option "Not now=<what happens then>" --users-get-it "<when>" --acts-on-answer self
```

`--changes` is what the owner or a user notices, and becomes the rest of the question. If nobody notices
anything yet, say that: `"which nobody notices yet and which prepares <what>"`. `--code` is what changes in
the code, once for each main part; all of them stand under Details. `--code-short` stands above the buttons,
after the size from GitHub.

A card that passes starts its context like this, then a blank line, then the state and the risk:

```
What was changed: the benchmark script, which times and grades answers.
- `scripts/example_bench.py`: a test case can now set a time limit. A slower answer fails.
- Docs and tests for it.
```

A file is, in plain text, a name or path that ends in an extension (`scripts/foo.py`, `foo.py`);
in backticks, any single token (`Makefile`, `src/sync`). "and/or" and a link are not files.

A merge ask is what `--kind merge` says. Without `--kind`, a card is read as a merge ask only when
it links a pull request and its question (not its context) says merge, merges, merged or merging.
That fallback reads English only; in another language pass `--kind merge`, and set
`OWNER_CARD_CHANGED_PREFIX` and `OWNER_CARD_MERGE_APPROVE` to the workspace's own wording. A card
that asks to approve a pull request, or that links pull requests for context, is not a merge ask
and may link several. On a merge card every linked pull request counts as one to be merged.

Words are counted in any script: each run of letters or digits between spaces is a word, and a
script written without spaces (Chinese, Japanese kana, Thai, Lao, Khmer, Myanmar) counts two
characters as one word.

`--users-get-it` and `--work-together` are shown to the owner as the last lines of the context. They
and `--changes` count toward the length; the code changes don't.

Not checked, because code cannot judge them: whether the owner needs to be asked at all, whether
someone has already asked, whether the pull request is approved and green, whether the commit id is
that pull request's current one, whether the example can happen, what could go wrong and how to undo
it, whether `--changes`, `--code` and the what-was-changed lines are true, clear or name the right files, whether a merge
really reaches only the test site, a pull request named by number without a link, which of a merge
card's links are for context only, and a card with a single button. A question sent some other way
than `ask-owner.py` is not seen.

A limit that is not a number holds every question (exit 4) until it is fixed, while the gate is on.

## Limits

Not covered: a message to the owner in a shared room, and a proactive result that names a destination,
a task or a thread. The gate checks that the author decided, not that the decision is true. A missing
task file or unreadable header publishes unchanged.
