# quota_status.v2 contract fixtures

How much of its provider's usage an agent's account has used, and whether its
sign-in works, for any provider. A heartbeat carries it as the top-level
`quota_status` when its `capabilities` list `quota_status.v2`; `schema.json`
describes that block.

It stands beside `quota_status.v1` (`health.quota`, Claude's five-hour and
seven-day windows) and replaces nothing: a sender may carry either, and a
receiver that knows only one reads that one. The block is at the top level, not
in `health`, so a broker that does not know it ignores it.

- `provider` names whose usage it is. A receiver keeps a name it does not know.
- `status` is `ok`, `not_logged_in` or `token_expired`. A sign-in the runtime
  renews by itself on its next start is not `token_expired`.
- `windows` lists each usage window with its own label, in the sender's order.
  Empty means the usage is not known, never that nothing is used. It is always
  empty unless `status` is `ok`.
- `checked_at` is when the agent learned this, which can be long before the beat.
- The block names no account and carries no credential. Who is signed in is
  `runtime_profile.v1`'s `identity`.

A receiver ignores keys it does not know, and leaves out a window it cannot
read. An unknown `status` makes the block unusable; the last good one is kept.

- `heartbeat.*.json`: literal heartbeats a bridge sends (an Antigravity agent, a
  Codex agent at its five-hour limit, a signed-out Antigravity agent).
- `response.*.json`: the `quota_status` key the broker adds for the owner at
  `GET /v1/agents/{agent}/recovery` for each heartbeat, received at 1790000000
  and read 30 seconds later. The other keys of that response are left out here.

The bridge (sonichi/sutando) and the broker each keep a copy of these files and
pin every file's SHA-256 in their tests, so a change is re-copied to both or
the tests fail.
