---
name: agent-glance
description: One small event per running Claude Code, built from its own hooks - what it is working on in its own words, the last lines of its terminal, and the question it is asking, which another program on this computer can answer. The groundwork for a phone view, sent by terminal-view. Off by default (AGENT_GLANCE_ENABLED); answering is a second switch (AGENT_GLANCE_ANSWERS). Not slash-invoked.
---

# agent-glance

The event, the answer's way back and the privacy rules are in [`docs/agent-glance.md`](../../docs/agent-glance.md).
This skill itself sends nothing. While the `terminal-view` skill is on, that skill's connection carries the events of the
agents in its terminal list to their owner, and the answers back. There is no screen for it yet.

## Turn it on

Set these in the host's `.env`, then restart the session. The hooks are registered in that session's own Claude
config folder at launch, and taken out again at the first launch after the setting is off.

- `AGENT_GLANCE_ENABLED=true`: collect, and show.
- `AGENT_GLANCE_ANSWERS=true`: also let `answer` settle a permission request or a question.

For a Claude Code that Sutando does not launch:
`python3 skills/agent-glance/scripts/install_hooks.py --config-dir <that session's config folder>`.

## Use it

```bash
python3 skills/agent-glance/scripts/glance.py show
python3 skills/agent-glance/scripts/glance.py answer <question id> allow      # or: deny
python3 skills/agent-glance/scripts/glance.py answer <question id> 2          # a choice: its option's id
python3 skills/agent-glance/scripts/glance.py answer <question id> 1 1,2      # one pick per part
```

`answer` is the owner's decision, so it refuses to run inside a coding agent's own shell: an agent does not approve its
own request. That is a rule, not a wall; a program with this user's rights could also type into the terminal.

## Files

- `hooks/glance_hook.py`: runs on each hook event; on a permission request it waits for the answer.
- `scripts/glance_state.py`: the record, the event, and every rule about questions and answers.
- `scripts/glance.py`: the local interface. `scripts/install_hooks.py`: registers and removes the hooks.
- `tests/agent-glance.test.py`.

## Limits

- Claude Code 2.1.335 or newer; an older one gives its raw lines only.
- Sutando's own sessions refuse `AskUserQuestion`, so there only permission requests appear as questions.
- A subagent's question is shown and answered in the terminal: a waiting hook would hide its dialog there.
- Plans, forms from MCP servers and the sandbox's network prompt say "needs you" and are answered in the terminal.
- Each tool call runs the hook twice, each text batch once in the background.
