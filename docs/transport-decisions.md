# Conditional transport decisions

MCP-02 asks for separate, evidence-backed decisions about the official Rust SDK
and Streamable HTTP. Both decisions are **deferred** at the current revision.
This document is the decision record; it is not an authorization to adopt either
transport. The existing stdio server, line framing, 1 MiB request bound,
negotiated protocol versions and CLI defaults remain unchanged.

A future `approved_for_prototype` decision requires its own named client
requirement, paired transcripts, explicit compatibility tests and a rollback
path. HTTP additionally requires a named client that needs HTTP plus an approved
access model covering binding, authentication, origin checks, authority over
local trusted Lua, session ownership, cancellation and disconnect. A passing
gate authorizes a bounded prototype only; shipping it requires a later decision.

```json
{
  "schema_version": 1,
  "topic": "official_rust_sdk",
  "decision": "deferred",
  "decision_utc": "2026-12-05T00:00:00Z",
  "owner": "mcp-reaper maintainers",
  "reason": "No named requirement or paired measured transcripts yet justify replacing the current dependency-light stdio implementation. The independent Python and TypeScript client harness establishes interoperability evidence for MCP-01 without authorizing an SDK migration.",
  "evidence": [],
  "acceptance": [],
  "compatibility": "Preserve stdio, line framing, the 1 MiB request bound, request ordering within each call, single-thread host execution, MCP negotiation for the published versions and the existing JSON-RPC error bodies. An SDK prototype must pass the independent client harness and the stdio integration suite before a later adoption decision."
}
```

```json
{
  "schema_version": 1,
  "topic": "streamable_http",
  "decision": "deferred",
  "decision_utc": "2026-12-05T00:00:00Z",
  "owner": "mcp-reaper maintainers",
  "reason": "No named client requires HTTP and no access model has been approved for exposing authority over local REAPER and trusted Lua. Adding a listening transport without binding, authentication, origin and session-ownership decisions would expand the trusted surface without a demonstrated need.",
  "evidence": [],
  "acceptance": [],
  "compatibility": "Stdio remains the default and only supported transport. Any future HTTP prototype must not change stdio framing, negotiated protocol versions, cancellation semantics, target isolation or existing CLI defaults."
}
```

## Gate checklist

Both records were evaluated independently:

| Gate | Rust SDK | Streamable HTTP |
| --- | --- | --- |
| Named client requirement | absent | absent |
| Paired measured transcripts | not supplied | not supplied |
| Compatibility test plan | not supplied | not supplied |
| Access model | not applicable | not approved |
| Rollback path | not required for deferral | not required for deferral |
| Decision | `deferred` | `deferred` |

The MCP-01 harness records independent client identity, negotiated protocol,
structured results, tool errors, extension checks and measured cancellation
behavior. Those observations support continued stdio qualification. They do not
constitute approval for an SDK or HTTP change.
