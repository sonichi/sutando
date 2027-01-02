---
name: ready-asks
description: "Every ask a finished pull request needs goes out at the same time: the review, a slot or exception from whoever decides about merges, and the owner's card. Off until a computer turns it on (READY_ASKS=on). Use its `status` before you tell anybody when a change comes, and its `ask` and `answer` whenever you ask somebody about one of your open changes or hear back."
user-invocable: false
---

# ready-asks

A change is late when people who could be asked at the same time are asked one after another, or when
a pause is passed on as a date and nobody asked for an exception. This skill looks at the state of the
work: who was asked, and who answered.

```bash
S="python3 skills/ready-asks/scripts/ready_asks.py"     # PR: full link or owner/repo#N
$S status                                    # each open change, its asks, the answers and their dates
$S ask PR release --who <who> --link <message>
$S answer PR release yes|no|pause --link <message> [--who <who>] [--date "<their words>"]
$S need PR try --who <tester>                # one more ask, by any name
$S skip PR owner --reason "<why>"            # not needed
$S ready PR                                  # finished, though still a draft or on hold
$S add PR    |    $S drop PR                 # not opened with `gh pr create`  |  not yours
```

**Before you tell anybody a time, read `status`.** A date may come only from an answer
shown there. The date of a pause doesn't count until an exception was refused.

## What is recorded for you

- **Whose change it is:** the agent whose `gh pr create` opened it. A shared GitHub login can't say that.
- **The review:** GitHub's review requests and reviews, and what `notify_reviewers.py` logged.
  A bot's comment is no answer. An approval that GitHub counts as enough settles the ask.
- **The owner:** every card sent with `scripts/ask-owner.py --kind merge --pr <link>`. Repeat `--pr` when
  one card covers several changes of one outcome. Another question about the change doesn't count.
  `status` shows when the card is closed; record what he said.

The other asks and answers you record with the commands above. `ask PR owner` writes to the same
`state/owner-asks.jsonl` as `ask-owner.py` and `own_prs.py record`.

## When a change is ready

It isn't a draft and has no hold label. Or **you asked somebody about it**, or ran `ready`: you don't
ask for a review of unfinished work, so an ask says "finished" even while the change is held as a draft
until a release. A draft nobody was asked about is still being built. If a hold label or the return to
draft is newer than your last ask, it wins until you run `ready` again or ask somebody.

## What you hear

At the end of a turn, once for each ask and round, never the owner and never a room:

- **missing:** nobody was asked;
- **no answer** for `READY_ASKS_AGAIN_MINUTES`: ask again or ask somebody else (never the owner);
- **`pause`:** not an answer to wait for. Ask for an exception. A refused exception is `no`, and its date counts.
  The owner's own pause settles his ask;
- **merged, but not live:** the change went into a branch that isn't live, an open `commitments` row of
  the owner names it (`pr:<repo>#<n>:…`), and no pull request takes it to the live branch.

## Turning it on

In the checkout's `.env` or the environment. Shell scripts read that file too, so write commas and no
spaces. Hooks are registered when the core launches:

```
READY_ASKS=on
READY_ASKS_ONLY=<instance id>,core
READY_ASKS_REPOS=acme/shop@main:review+release=the-captain+owner+live,acme/shop:review
```

Leave `READY_ASKS_ONLY` out for every agent; `core` is the core. Each entry of `READY_ASKS_REPOS` is
`owner/repo[@branch]:ask[=who answers it]+ask…`, with a comma between entries; the entry with the branch wins, and `live`
marks the branch users get. List `owner` only where he decides (the live site, money, his name, his own
computers). A repository that isn't listed needs a review only. Who decides stays in this file on the
computer, never in a repository. After a change, run `status`: it names an entry it can't read.

## Limits

- Claude Code only for the hooks. Without them the commands work; nothing is told at the end of a turn.
- It tells an agent at the end of a turn, so an agent that has no turn hears nothing.
- GitHub is read beside the turn: at its end, and during a long one every five minutes while tools run. What is
  older than 15 minutes isn't judged, so a turn end can be silent and the next one speaks.
- A review request that GitHub makes by itself from CODEOWNERS counts as asked.
- A review from the login that opened the change is not seen, because GitHub gives both the same name. Where
  agents share a login, record it with `answer PR review`.
- `gh pr create … || gh pr view …` records the change it prints, even if another agent opened it. Use `drop`.
- It knows that somebody was asked, not whether the ask was clear or reached them.
- After a change request it doesn't check that the reviewer was asked again; `own-pr-shepherd` does.
- A fault of its own stays silent.
