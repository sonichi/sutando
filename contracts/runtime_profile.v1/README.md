# runtime_profile.v1 contract fixtures

Which model the core and each worker run, the models its runtime offers to
switch to, the account's plan name, and the account the core is signed in to
(`identity`: its email and organisation, each optional, the key absent when
neither is known; served only to the agent's owner). A heartbeat carries it as
`runtime_profile` when its `capabilities` list `runtime_profile.v1`;
`schema.json` describes that block.

A pool worker's own agent sends its own block: its model, no switch options,
and the plan and `identity` of the Claude folder it signs in from. A worker's
block always carries `shared_with_core` as a boolean, and the core's never
does: `true` on the core's folder, where its plan, identity and usage (its
`health.quota`) are the core's and a client says so; `false` on its own
account. A worker block also carries no switch options and no workers. A shared
worker started before its launch model was recorded sends `model: null` (a
client shows the model as not reported); a null model needs
`shared_with_core: true`.

The block itself names no lane: the schema accepts a block without the key only
as the core's (`oneOf` on the key's presence), so a receiver checks presence
against the sending agent's role. Until every copy of this contract and the
broker pass `false` through, a client reads a missing key as "not marked
shared", never as unknown.

The block carries no usage and no limit state. The heartbeat's `health.quota`
(`quota_status.v1`, `contracts/quota_status.v1/`) is the one source of both.

- `heartbeat.*.json`: literal heartbeats an engine sends (Claude core with a
  Claude and a Codex worker; a Codex core; a core whose status is blocked,
  with a worker that reported nothing).
- `response.*.json`: what the broker serves the owner at
  `GET /v1/agents/{agent}/runtime-profile` for each heartbeat, received at
  1790000000 and read 30 seconds later.

Each repo that copies these files (sonichi/sutando, ag2-space/ag2space-backend,
ag2-space/cinny-webclient) pins every file's SHA-256 in its tests, so a change
is re-copied to all three or its tests fail.
