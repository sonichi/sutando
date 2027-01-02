---
name: card-check
description: "A check on a decision card before it goes to the owner, off until a computer turns it on (CARD_CHECK=on). A question of one of four plain kinds goes to the lead agent first and reaches the owner only when the lead sends it up or has not answered in time; everything else goes to the owner at once. A merge card must link the message of whoever tried the change, or say it was not tried. Runs inside scripts/ask-owner.py; nothing to invoke."
user-invocable: false
---

# card-check

Some questions do not need the owner: a design choice, who reviews, a wording, the order of work.
With this check on, such a question goes to the lead agent first; every other question (a merge,
money, a credential, no kind, an unknown kind) goes to the owner at once, as before. It is an
`owner_question_gate` (skills/MANIFEST.md): `scripts/ask-owner.py` runs it before it sends or
records anything, and a refusal exits 3 and prints what to do next. It ships off: `CARD_CHECK` and
`CARD_CHECK_COUNT` in `manifest.json` are `off`. Turning either on is the owner's decision.

## What the sender writes, as lines of `--context` (the prose is not judged)

| Line | Meaning |
|---|---|
| `card-kind: <kind>` | The question's kind. Plain kinds: `design-choice`, `who-reviews`, `wording`, `order-of-work`. |
| `question-ref: <id>` | One id per question, the same on every card for it. |
| `lead-card: <card id>` | The lead's card for this question; an answer counts for that card only. |
| `lead-asked: <time with zone>` | When the lead was asked; needed for the wait. It can only lengthen it and proves nothing. |
| `urgent: yes` | The lead gets the short wait, also at night. |
| `tried-by: <link>` | Merge cards: the message in which someone else says what they tried. |
| `Not tried: <reason>` | Merge cards: nothing could be tried; a reason of three words or more. The owner reads this line. |
| `pr-author: <agent id>`, `pr-helper: <agent id>` | Merge cards: who opened the pull request, and a helper that acted for them. |

## What happens

- **A plain kind, no lead's card named:** refused. Ask the lead in a direct chat with the lead
  only (nothing enforces where yet), then send the card again with `question-ref:`, `lead-card:` and `lead-asked:`.
- **The wait** (15 minutes; 5 when urgent) **is not over:** refused, with the minutes left. **Over:**
  the card goes, and must say so: the check refuses once more with the exact line to add. Until
  the lead's card can be read that line is "Lead's card not checked.", never "did not answer".
- **Night** (10 PM to 8 AM, the owner's zone): a plain question that is not urgent waits for 8 AM.
- **A plain kind that names a pull request:** the target branch is looked up. Into `main`, not
  found, or named by a number alone: to the owner. So is any card when `CARD_CHECK_LEAD` is empty.
- **The plain list is broken** (not four entries, a forbidden entry, or its hash differs from
  `CARD_CHECK_PLAIN_KINDS_HASH`): a card that declares a listed kind is refused with the fix;
  every other card goes to the owner. Only the owner changes the list.
- **A merge card** (`--kind merge`) without a try link is refused once, with both ways out: add
  `tried-by:` with a link, or the line `Not tried: <reason>`. A name is not a link. The first
  merge card that names one pull request (not several) and states `pr-author:` writes the author
  record; with none, the card must carry "Author not known."

## Still the sender's

Whether a declared kind is true is the sender's word. The check reads no lead state and runs no
timer: a waiting card goes up when its sender sends it again. Reading the lead's card and the
linked try is not built, so neither is verified yet and any link passes: keep the check off until
both readers exist. Until then a merge card carries "Try not checked: <link>".

## Records

`<workspace>/state/card-check/counts.jsonl`: one row per card while either switch is on (ids, kind,
outcome; never the card's text); a failed write is logged and changes nothing else.
`author-records.jsonl` beside it: a hash-chained list of who opened each pull request; a chain
that does not verify means no author is known.
