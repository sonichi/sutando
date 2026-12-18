# Sutando documentation

This is the canonical map of Sutando's maintained documentation. Start with the
path that matches what you are trying to do; feature-specific agent procedures
remain colocated in `skills/*/SKILL.md` and are linked rather than duplicated.

Machine-readable ownership and lifecycle metadata lives in
[`catalog.json`](catalog.json). CI checks that every Markdown document under
`docs/` is listed here and in the catalog, and that local Markdown links resolve.

## Start here

- [Interactive s.space overview](../skills/tutorial/assets/getting-started.html) — download/open the HTML in a browser to explore agents, teamwork, calls and Commons.

- [Configure a workspace](workspace-config.md) — defaults, overrides, and
  resolver APIs.
- [Run Codex as the core](codex-core.md) — core selection, setup, and rollback.
- [Run the Claude core on setup tokens](claude-setup-token.md) — per-account tokens past the browser login's time limit, with account switching.
- [Use built-in tools](built-in-tools.md) — authoritative capability catalog.
- [External runtime dependencies](runtime-dependencies.md) — what must be
  installed, what only a feature needs, and what to vendor when embedding.

## Agent instruction detail (relocated from CLAUDE.md, 2026-08-17 context diet)

- [Channel access control](access-control.md) — per-channel tier rules and gates.
- [Core pool + standing sessions](core-pool-standing-sessions.md) — how the lead-follower pool composes with standing sessions; design record, not yet implemented.
- [Worker pool design (v1)](worker-pool-design.md) — the normative v1 worker-pool design: durable worker identities, one delivery sentinel per recipient, and a router that runs as the core watcher's handler over an owner-declared roster.
- [Worker pool design notes](worker-pool-design-notes.md) — the record behind the v1 design: rejected alternatives, the failure model taken from the #3860 draft, and the owner decisions it encodes.
- [Migration transition window](migration-transition-window.md) — 30-day reader fallback.
- [Learn from demonstration](learn-from-demonstration.md) — owner-taught preference capture.
- [Tutorial delivery](tutorial-delivery.md) — the `tutorial` skill: voice walkthrough and the s.space Getting started page.
- [Graceful shutdown](graceful-shutdown.md) — which restart path signals the core to exit cleanly.
- [Proactive loop rationale](proactive-loop-rationale.md) — the measurements and incidents behind each step of `skills/proactive-loop/SKILL.md`, which itself carries only the commands.
- [Task dependency planning](task-sequencing.md) — plan runnable work from dependencies and supplied outcomes.
- [Task watcher hosting modes](task-watcher-hosting-modes.md) — session watcher vs the supervisor's standby: the tag, the two per-inbox verdicts, the readiness proof, the handoff contract and its timings, the known gaps.
- [CLAUDE.md moved detail](claude-md-moved-detail.md) — verbatim parking for relocated snippets.
- [Subagent delegation](subagent-delegation.md) — when to spawn a subagent and how to pick its model.

## Guides and examples

- [Community use cases](community-use-cases/README.md)
  - [Self-healing install](community-use-cases/self-healing-install.md)
- [Set up automatic wire-list regeneration](regen-wire-list-setup.md)
- [GAIA-100 benchmark run (2026-08-26)](benchmarks/gaia-100-2026-08-26.md) — 76/100 blind-scored, and how to rebuild the suite.

## Operations

- [PR-watch runner lifecycle](pr-watch-lifecycle.md) — thread and process draining, shutdown limits, and isolated verification.
- [Recovery issue metrics](recovery-issue-metrics.md) — persistent issue IDs and recovery-rate definitions.
- [Incident 2026-11-14: orphaned busy-loops stall the core](incidents/2026-11-14-orphaned-busy-loops.md) — cause, impact, resolution, prevention, and a high-load runbook.

- [Release process and migrations](release-process.md)
- [Workspace sync across machines](workspace-sync.md)
- [Per-host workspace convention](workspace-hosts-convention.md)
- [Per-host carried-path rules](workspace-per-host-paths.md)
- [State-sync allowlist design](state-sync-allowlist.md)
- [Testing and coverage](testing-coverage.md)
- [Black-box benchmarks](benchmarking.md)
  - [Comprehensive benchmark: revision `3a73e03`, 2026-08-24](benchmark-reports/2026-08-24-3a73e03.md)
- [Voice-agent test framework](voice-agent-test-framework.md)

## Reference

- [Connections: one install, several homeservers](connections.md)
- [Host CLI bindings](host-cli-bindings.md)
- [DotSpace homeservers](dotspace.md) — which homeservers are AG2-operated, the well-known block, the `core.dotspace` config.
- [Remote gateway protocol](remote-gateway-protocol.md)
- [Sparrow MCP turn grants](mcp-turn-grants.md) — bounded grant reads and per-call authorization.
- [Slack bridge](slack-bridge.md)
- [Generated `src/` module map](src-map.md)
- [Workspace operational contract](workspace-contract.md)

## Architecture and decisions

- [Architecture boundaries](architecture-boundaries.md)
- [Agent-native design rules](agent-native-design-rules.md) — the rules every contribution follows: an agent can do what a person can through an Action; what an agent needs from a person is a control, not a sentence; the contributor and reviewer checklist.
- [ag2-sparrow v1 delivery contract](sparrow-v1-contract.md)
- [D1 identity/state census (strangler Slice 1)](census/d1-identity-census.md)
- [The file delivery protocol as a formal state machine](delivery-protocol.md)
- [Sparrow delivery identity — frozen definitions](sparrow-delivery-identity.md)
- [Mediated capability layer RFC](design-mediated-capability-layer.md)
- [Claude Code hook contract v1](runtime/claude-hook-contract-v1.md)
- [Workspace two-space model](workspace-design.md)
- [Core health verdict + severity gate](design-core-health-verdict.md)
- [Health snapshot: `GET /health`](health-snapshot.md)
- [Core recovery record (`core_recovery.v1`)](core-recovery-record.md)
- [Pointer Teacher design](pointer-teacher-design.md)
- [Credential resolution by capability (G8)](design-credential-capability-resolver.md)
- [holder_lock: the one flock-and-holder primitive](design-holder-lock.md)
- [ADR 0001: Pointer Teacher brain](adr/0001-pointer-teacher-brain.md)

## Documentation contract

Each `docs/**/*.md` file must:

1. be linked from this index;
2. have one entry in `docs/catalog.json` with `title`, `audience`, `status`,
   `canonical_for`, and `last_verified`;
3. use relative links for repository-local content;
4. name one canonical document for a policy or contract instead of copying the
   same normative text into multiple files.

Allowed lifecycle statuses are:

- `canonical` — authoritative for the named contract or policy;
- `active` — maintained guidance or reference, but not the sole authority;
- `draft` — under discussion and not operational policy;
- `historical` — retained for context and not current guidance.

`last_verified` is an ISO date when the document was checked against current
behavior. It may be `null` for legacy documents not yet verified under this
contract; release preparation must surface and resolve `null` for every document
affected by that release.

Run the audit locally:

```bash
python3 skills/release/scripts/docs_audit.py
```

## Local reliability evaluation

- [Retained learning windows](learning-window.md) — optional collector and pending-evidence contract.
- [Concluded reliability evaluation](reliability-v3-results.md) — Rui's full-day testimony, measured components and limitations.

- [GitHub verification receipts](github-verification.md) — bounded PR evidence and governed foreground publication.

- [Outstanding cron payload preservation](cron-outstanding-payload.md) — immutable prompt tasks until retirement.

- [Task wedge detection](task-wedge-detection.md): detector coverage, recovery, origin-message status and latency evidence.
