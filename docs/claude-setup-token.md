# Run the Claude core on per-account setup tokens

A browser sign-in (`/login`, `claude auth login`) has a hard time limit of about 29 days. When it is
reached the core stops answering, its pane shows `Login reached its time limit · Please run /login`,
and refreshing does not help. A token made with `claude setup-token` lasts about a year and is meant
for unattended use. Because it lives that long, it is never handed to Claude Code itself: only the
credential proxy holds it, and only an authenticated core session can make the proxy use it.

Each setup token belongs to one Claude account. For whichever account the core is on, the credential
proxy uses that account's setup token when one is stored, and that account's own sign-in when none is.
Switching accounts (the account card, or Settings) keeps working with no restart: switch to an account
without a token and its sign-in is used; switch back and its token is used again.

macOS only, and only when the core is routed through the local credential proxy (the default). In
direct mode (status-line quota tracking with the proxy off) setup tokens are not used, and startup
refuses a folder whose only credential is a setup token, with a message saying why.

## Store a token for an account

1. Make sure the core is on the account you want (the account card says which).
2. In a terminal on the Mac that runs the core, run `claude setup-token` and follow the link it prints.
   It prints the token at the end.
3. From the engine checkout, run:

   ```bash
   python3 src/claude_setup_token.py enroll
   ```

   It names the account and asks for the token at a Keychain prompt (not echoed, not on any command
   line). It is stored as the Keychain item `CLAUDE_CODE_OAUTH_TOKEN_<account key>` (account `sutando`),
   where the account key is the one the account switch uses. Do not paste a token into chat.
4. After the first token on this Mac, restart the core once. Later tokens apply at once.

`python3 src/claude_setup_token.py status` says whether the current account has a token; it never
prints one. The account card says "on its setup token rather than its sign-in" for such an account.

## How it works, and what is exposed

- **A per-launch client secret.** Each launch of the core (or a worker sharing the core's folder),
  routed through the local proxy, is issued a fresh random secret (32 bytes). The launcher puts it in a
  one-time 0600 file in an owner-only directory (`<workspace>/state/claude-setup-token/`, 0700); the
  pane reads it into `CLAUDE_CODE_OAUTH_TOKEN` for that one `claude` process, deletes the file, and
  publishes a process record, `pid-<session>.<generation>`, holding the process id and its start
  time. The generation is random per launch and is also written into the launch's registry line, so
  each launch has its own record and a superseded launch that starts late cannot replace the current
  one's. The secret is never on a command line and never in tmux's session or global environment. If
  the file cannot be read, is empty or lacks its generation, Claude is not started. Concurrent launches
  update the registry under a lock, so none loses its line; records of no current line are swept then.
- **The proxy authenticates the caller.** It substitutes a setup token only for a secret listed in the
  owner-only registry whose launch is still running: that line's own record must exist and carry its
  generation, and the recorded process id must still be the same process (same start time), so a
  reused process id does not count (constant-time compare). An unknown secret, a superseded launch's
  secret, or none at all never gets a setup token; a refused secret gets a 401 and is never forwarded.
- **Expiry after exit has a grace period of up to 5 seconds.** On purpose, the proxy reuses a process's
  start time for `START_CACHE_MS` (5 seconds, in `credential-proxy.ts`, timed on a monotonic clock)
  rather than running `ps` on every request. So a launch's secret is honoured for up to 5 seconds after
  its `claude` exits, and refused from then on.
- **Rotation.** A relaunch replaces that session's secret; the previous one stops working at once
  (its registry line is gone, so the grace period does not apply). Another session (a pool worker)
  keeps its own.
- **What Claude Code sees.** Only its own per-launch secret, which is useless outside this proxy and
  that launch. In Claude Code 2.1.322 the variable is not passed to Bash tool processes (checked with a
  tool call that ran `env`). The setup token itself is held only by the credential proxy, which
  reads it from the Keychain asynchronously (re-read every 60 s, at once when Anthropic refuses it).
- **Scope of the secret.** Hooks, MCP servers and other processes Claude Code starts may inherit it.
  File modes keep it from other users, not from processes of the same user. Such a process can use it
  only through this proxy, only while that `claude` process runs (plus the grace period above), and
  never sees the setup token.
  Claude Code's own subprocess scrub (`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`) is not used: it also forces
  the permission mode to default.
- **Accounts.** The proxy reads the folder's account once per request, so the token sent and the
  account its quota is recorded against always match, even during a switch.
- **Workers on their own Claude folder** never get a secret and keep their own account.
- `src/startup.sh` and `src/restart.sh` drop an inherited secret first, so it is never written to
  `.credentials.json` and never reaches a relaunched or worker session.
- The cold-start sign-in check (`src/auth_preflight.py`) accepts an account that has a setup token,
  using the same route rule as the launcher. A folder with no account at all (never signed in) still
  needs one sign-in, because a token is bound to an account.

## Rotate or remove a token

- Rotate: run `claude setup-token` again and `python3 src/claude_setup_token.py enroll` for the same
  account. The proxy picks the new token up within 60 seconds, or on the next request if the old one
  was revoked.
- Remove (roll back to the browser sign-in for that account):

  ```bash
  python3 src/claude_setup_token.py remove
  ```

  When the last token is removed, restart the core so it stops being issued a client secret.

## Recovery

- A session whose secret is refused (401) recovers only by relaunching the core: `/login` inside the
  session cannot override the secret in its environment.
- An account with no setup token whose sign-in has expired gets a 401 in a session started with a
  secret; sign in again (`claude auth login`) and relaunch.

## Not covered here

- The desktop app runs its own `claude auth status` sign-in check before starting the core; it needs a
  matching change to accept a setup token.
- Interactive Claude Code may call account endpoints (profile, usage) on its own; those calls carry
  only the client secret and may show as unavailable in `/status` or `/usage`. A launch gets a secret
  once any account on this Mac has a token, not only the active one, so that a later switch to an
  account with a token needs no restart; on an account without one those views may also degrade.
