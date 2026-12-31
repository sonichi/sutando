# Sparrow MCP turn grants

The optional Sparrow MCP name shim forwards a tool call only when the tool is
granted to its launch. When `AG2_MCP_SHIM_GRANT` is set, it also rereads a
per-turn grant file before each call. The Codex adapter uses this second check
because its MCP server outlives individual turns. The grant writer is
[`mcp_stdio.write_grant`](../packages/ag2-sparrow/ag2_sparrow/mcp_stdio.py), and
[`mcp_name_shim.Grant`](../packages/ag2-sparrow/ag2_sparrow/mcp_name_shim.py) owns
the reader and authorization decision.

A valid grant names the shim's launch, lists the server tool name, and has a
finite numeric `expires` value later than the current time. Boolean expiries
are invalid. This check adds no maximum TTL; the adapter still chooses the
turn's lifetime. A grant for another launch or tool, an expired grant, or a
missing grant refuses the call before the upstream server sees it.

The reader opens nonblocking where the platform supports it, requires the
opened object to be a regular file, and reads at most 65,537 bytes to enforce a
64 KiB UTF-8 byte limit. Directories, FIFOs, oversized files, unreadable or
unparseable state, excessive JSON nesting and invalid expiries grant nothing.
On platforms with `O_NOFOLLOW`, symlink paths remain refused. This does not
promise an I/O deadline for a stalled filesystem.

A refused call returns the existing “no live turn grant” JSON-RPC error and
leaves the connection available. A subsequent call can succeed once the
adapter publishes a valid grant. There is no cached authorization to survive
retirement or replacement of the grant file.

This contract belongs to Sparrow's shim, independent of the agent engine.
Engines using `AG2_MCP_SHIM_GRANT` get the same checks; launch-only consumers
that leave it unset retain their existing per-launch authorization. The Codex
adapter's separate restrictions on which turns receive tools are described in
its [adapter README](../packages/ag2-sparrow/ag2_sparrow/adapters/codex/README.md).

Malformed local grant state is the failure condition covered here. These
checks do not establish a remote exploit or replace filesystem permissions,
the adapter's sender-tier policy, or the upstream server's authorization.
