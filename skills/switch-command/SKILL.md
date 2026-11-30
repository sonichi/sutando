---
name: switch-command
description: "The owner asks from Telegram, Discord, Slack, local chat or local voice (a conversation with no cards) which model, runtime or account the core is on, for the list, or to switch the model or runtime: run one script and send what it prints. Owner-only, private conversation only; on s.space the cards answer instead."
user-invocable: true
---

# switch-command

Use it when the **owner's task did not come through s.space** and asks to see or change the core's
model, runtime or account: "/model", "which model are you on", "switch to opus", "/runtime", "switch
core to codex", "/account", "which account". Read which command the words ask for, run it, and send
what it prints as the task's answer:

```bash
python3 skills/switch-command/scripts/switch.py --task-file <task file> model   [list | switch <name>]
python3 skills/switch-command/scripts/switch.py --task-file <task file> runtime [list | switch <codex|claude>]
python3 skills/switch-command/scripts/switch.py --task-file <task file> account [list | switch <name>]
```

With no verb it shows what is in use. Exit 0: the answer is on stdout. Exit 1: the answer says what
failed. Exit 3: the task came through s.space, so post the card (`model-switch`, `runtime-switch`,
`account-switch`) instead. Never run a switch script yourself for such a task.

## Who may ask

The script decides, from the task's own headers (`src/text_conversation.py`), never from the words:

- **The owner only**: `access_tier: owner` with no `collaborator`. A task with no tier is refused on
  every bridge. Anyone else gets the one line the cards give them (`src/card_words.py`); nothing is
  switched for them, and the only thing read is the model's name for a team member's model question.
- **A private conversation only**: a Telegram private chat, a Discord DM, a Slack DM, local chat or
  local voice. A group or channel gets "ask me in our DM".
- Known limit: a Discord task has no header that says "DM"; the test is that the bridge wrote both
  the channel and the server name as `DM`.

## What it does

Every fact and every switch is another skill's own; this script only words the JSON they print.

| Command | Runs |
|---|---|
| `model` / `model list` | `model_card.py status` / `list` |
| `model switch <name>` | `model_card.py pick --to text:<source> --model <name>` |
| `runtime` / `runtime list` | `runtime_card.py status` |
| `runtime switch <rt>` | `runtime_card.py pick --to text:<source> --runtime <rt>` |
| `account` / `account list` | `account_card.py list` (labels only) |
| `account switch <name>` | nothing: refused, with where the switch can be made |

A switch answers at once that it started. How it ended is written by the card script as a proactive
message addressed to the same bridge, so a switch is started only from Telegram, Discord or Slack;
local chat and local voice can show and list, and are told where to ask for a switch. A runtime that
is not signed in is refused with "sign in on the computer that runs the core". A sign-in code or token
is never asked for or accepted in chat.
