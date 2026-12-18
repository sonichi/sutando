---
name: mac-quick-actions
description: "Direct voice tools for small Mac jobs that otherwise go to the core as a task: make a folder on the Desktop, in Documents or in Downloads, and open a Mail reply draft with the text filled in (never sent). Loaded at voice-agent startup as a manifest skill; not slash-invoked."
user-invocable: false
---

# mac-quick-actions

Voice tools that finish in about a second, for requests the voice agent used to hand to the core
(about 28 s in the voice log). Offered to the desk voice session on a Mac only: never on the
phone agent's tool table, and not at all on another platform.

## Tools

| Tool | What it does | What it never does |
|------|--------------|--------------------|
| `make_folder` | Makes a new, empty folder on the Desktop, in Documents or in Downloads. | Move, rename, overwrite or delete anything, or touch anything outside those three folders. |
| `mail_reply_draft` | Opens a reply to the message selected in Mail and puts the given text at the top of the draft. | Send. The draft stays open for the user to read and send. |

## Rules

- A folder name is a plain name: no `/`, no `..`, no leading dot, no control or lookalike characters.
- The place itself must be a real folder, not a link.
- A folder that is already there is left exactly as it is. A file or a link with that name is refused.
- `mail_reply_draft` needs a message selected in Mail and Automation permission for Mail. It sets
  the text through Mail itself, on the reply it opened: no paste, no keystroke, no clipboard. It
  says `drafted` only after reading the text back; otherwise the reply is left open without it
  (`opened_empty`). It returns nothing read from the message.

## Not here

Moving a file into the folder. A move is only safe as one operation that cannot replace anything
and cannot be redirected while it runs; until the tool has that, moving stays with the core.

## Tests

`tests/mac-quick-actions.test.ts` covers the name rules, making a folder in a temporary home, that the
Mail script contains no send, and where the tools are offered.
