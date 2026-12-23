# Learn from demonstration (moved from CLAUDE.md 2026-08-17)

## Learn from demonstration

When the user says "learn this", "remember my preference", "I always do it this way", or demonstrates a pattern:

1. **Extract the durable fact.** What is the user teaching? A preference, a workflow, a style choice, a correction?
2. **Classify it:**
   - *Preference* → update `<workspace>/.claude-sutando/projects/<slug>/memory/user_profile.md` (add to "Observed additions")
   - *Feedback/correction* → create or update a feedback core-memory file at `<workspace>/.claude-sutando/projects/<slug>/memory/feedback_*.md`
   - *Process/workflow* → save as a note in `notes/` with tag `[workflow, learned]`
3. **Update the core-memory index** `MEMORY.md` if a new file was created. For a rule that must last, state the rule itself in its `MEMORY.md` line, whether the memory file is new or one you added to.
4. **Read it back, then confirm briefly.** Run `python3 src/saved_rule_check.py --file <the file you wrote> --text "<the rule>"` and say what it prints, naming the file:
   - `loaded-every-session` → "saved to <file>, and it is loaded every session". Only this outcome may be called a standing rule. For a memory rule, the file to check and name is `MEMORY.md`.
   - `read-on-demand` → "saved to <file>; it is read on demand".
   - `not-saved` (the read-back failed, the file is a handoff note, or the memory folders differ) → say it was not saved and why. Never confirm a save from the write alone.

### Where a rule that must last is kept

"Saved" means the write succeeded and the rule's text was read back from a place a later session is given or can load from: not a handoff note, and not a memory folder other than the one the CLI loads (below). "Loaded every session" is a second, separate fact: the rule's own text is in context without anyone opening a file. It holds only for:

- `PERSONAL_CLAUDE.md`, the part above the `<!-- COMPACT-CORE-END -->` line (the whole file when it has no such line): `src/personal-claude-compact-hint.sh` injects it at session start, on resume and after a compaction, in core sessions only (`SUTANDO_CORE_SESSION=1`).
- The core-memory index `MEMORY.md`, as the CLI loads it: the first 200 lines or 25,000 bytes, whichever ends first. A rule counts only when an index line inside that part states the rule itself. A line that only points to a memory file does not: the rule's text is then not in context.
- `CLAUDE.md` / `AGENTS.md`, for rules shared by every install (a change to the repository, not a per-user save).

Read on demand only:

- A topic memory file (`user_profile.md`, `feedback_*.md`). Nothing loads it; a session opens it when an index line sends it there. A rule written only there is saved and read on demand, however its index line reads.
- `PERSONAL_CLAUDE.md` below the marker, the same file in a session that is not the core, and `notes/`.

Not a place to keep a rule:

- A handoff (relay) note. `session-state.md` shows it for one handoff and the next handoff rebuilds the file without it (`skills/relay/SKILL.md`). The note may at most point to where the rule was saved.

**Which memory folder.** The CLI loads memory from `<claude home>/projects/<slug of the core's working folder>/memory`, that folder being the one `scripts/core-working-dir.sh` resolves; the engine reads `$SUTANDO_MEMORY_DIR` when set, else the same shape for the checkout. They differ when the core is launched from a separate working folder or an override is set. `saved_rule_check.py` compares the two and answers `not-saved` when they differ: do not claim the save, and report the two folders.

Examples:
- "I prefer dark mode mockups" → update user_profile.md with design preference
- "When you draft emails, always start with the ask, not the context" → create feedback_email_style.md
- "Here's how I deploy: git push, then run make deploy, then check /status" → note with [workflow, learned]

