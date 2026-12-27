---
name: flaky-to-author
description: "A flaky test goes to its author, not to the owner. Use when a test fails intermittently: name the scenario's author by blame, find or file the flaky issue assigned to them, and get the command that asks their agent."
user-invocable: true
---

# flaky-to-author

A flaky test goes to its author: run this, never ask the owner.

```bash
python3 skills/flaky-to-author/scripts/flaky-to-author.py --repo OWNER/NAME \
  --test-file PATH --scenario NAME --run https://github.com/OWNER/NAME/actions/runs/ID [--dry-run]
```

It prints the author, the tracker issue (assigned to them), the `flaky:` line to cite, the
author's agent from the reviewer roster and the `notify_reviewers.py` command that sends the ask.
For a shell suite, or a Python suite that reports with its own `check("title", …)` or keeps its cases
in a table that a loop reports by name, NAME is the check's title, as the file or the failing run prints it (without a trailing `— detail`).
`--help` lists the author rule and the exit codes; `--dry-run` writes nothing and sends nothing.

For a shared GitHub login marked with `identity_caveat` and without a usable direct agent, the
skill checks the blame commit for a `Stand:` trailer. The trailer must identify one reviewer
roster key, Stand ID, or explicit `stand_label` for that same actor. In a GitHub squash, repeated Stand lines must
agree; conflicting attribution cannot select a Stand. If none resolves, set
`config.default_shared_login_agent` in the skill manifest to a reviewer roster key for triage.
A blank default leaves the issue assigned to the GitHub login and exits 4 without an agent ask.

The skill also declares an `owner_question_gate` (`scripts/flaky_gate.py`): `scripts/ask-owner.py`
refuses (exit 3) a question that mentions a flaky test unless every flake it is about is cited as
`flaky: OWNER/NAME#N FILE::SCENARIO` with an open, assigned tracker. Remove the skill and ask-owner
asks as before.
