---
name: mac-quick-actions
description: "Direct voice tools for small Mac jobs that otherwise go to the core as a task: make a folder and move a file into it, and open a Mail reply draft with the text filled in (never sent). Loaded at voice-agent startup as a manifest skill; not slash-invoked."
user-invocable: false
---

# mac-quick-actions

Voice tools that finish in about a second, for requests the voice agent used to hand to the core
(about 28 s in the voice log). macOS only; on another platform each tool answers with a
`macOSOnly` error.

## Tools

| Tool | What it does | What it never does |
|------|--------------|--------------------|
| `make_folder_and_move` | Makes a folder on the Desktop, in Documents or in Downloads, and optionally moves one file from that same place into it. | Overwrite, delete, or touch anything outside those three folders. |
| `mail_reply_draft` | Opens a reply to the message selected in Mail and puts the given text at the top of the draft. | Send. The draft stays open for the user to read and send. |

## Rules

- A folder or file name is a plain name: no `/`, no `..`, no leading dot.
- A file is matched by its exact name, or by its name without the extension when exactly one file
  matches. Several matches are returned as candidates.
- A move is refused when something with that name is already in the folder.
- `mail_reply_draft` needs a message selected in Mail and Accessibility permission (it pastes the
  text, then puts the clipboard back).

## Tests

`tests/mac-quick-actions.test.ts` covers the name rules, the move plan against a temporary
directory, and that the Mail script contains no send.
