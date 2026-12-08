# Transport waits and instance discovery

This note records the two client-visible boundaries changed for synchronous Lua
waits and stale bridge registrations. The stdio transport itself is unchanged:
line framing, negotiated protocol versions, the 1 MiB request bound and the
global CLI timeout remain the same.

## Per-call `execute_lua` wait

`execute_lua` accepts an optional `timeout_ms` integer from 1 through 60,000.
It overrides `--timeout-ms` / the 3,000 ms global default for that one call
only. Omitting it preserves the existing global behaviour. Values outside the
range, non-integers and non-numbers are rejected by the published schema before
a bridge request is written.

This wait is not an execution deadline. It changes how long the MCP server polls
for the bridge response. It does not interrupt Lua, preempt a blocked native
call, cancel deferred work or roll back side effects. `timeout_ms` is an MCP
transport option and is removed before the `execution_json` envelope is sent, so
older bridge scripts do not reject it as an unknown Lua argument.

If the wait expires, the tool returns an error that states the execution outcome
is unknown: the chunk may have run, may still be running, or may have changed
the project or external state. Inspect the affected state before retrying.
For cooperative work that can yield between slices, use `start_lua_job`; a job's
`mcp.yield` / `mcp.sleep` / `mcp.progress` calls are pollable and survive a
client disconnect. A job still cannot preempt a blocked native call or modal
dialog. Long synchronous native work should therefore use a wait long enough for
the observed operation or move bounded work into a cooperative job.

Timeouts do not retry or replay the source. The client removes its unpublished
request and response files as before. The default global timeout is unchanged
and applies to every other tool.

## `list_instances` and stale registrations

`list_instances` is a manifest-only local read of
`instances/INSTANCE-ID.json`. It never opens a request file for a discovered
instance, never sends a REAPER RPC and never uses a manifest's `spool_directory`
to choose a destination. Paths are derived from the private registry root and
the validated instance ID. A manifest cannot redirect reads or writes to an
untrusted path.

Availability is computed from the manifest heartbeat in the same way as before:
a heartbeat of zero, an expired heartbeat (10 seconds) or an implausibly future
heartbeat is not available. The default response now omits those stale rows.
Pass `{"include_stale": true}` to include them for diagnosis. Stale rows remain
`available: false` and cannot be selected for work. When exactly one live
instance remains, it is still selected automatically.

Filtering only changes the response array. It does not clean up, delete or
rewrite manifests, spool directories, retained Lua jobs, artifact workers,
published artifacts or leases. Operators who want to reclaim stale state should
inspect the registry and instance spool explicitly; automatic deletion is
deliberately not part of discovery because an absent or expired heartbeat is not
proof that retained work is disposable.

`read_instances` in `src/bridge.rs` already reads bounded manifests with
`O_NOFOLLOW` on Unix and validates IDs, session labels, versions and manifest
ownership. `list_instances` adds an in-memory stale filter after that read.
There is no live liveness probe in this path and no per-instance timeout wait.

The reported approximately 12-second first discovery was not the manifest read.
The server's startup artifact-maintenance pass walked the registry and spawned a
POSIX `ps` process-identity probe for every historical manifest before the first
tool request was handled. Maintenance now starts in a background thread and
uses the same heartbeat rule as discovery to skip stale or far-future instances
with no retained state. Each pass rotates through at most 32 candidates, uses a
250 ms probe budget, and bounds each POSIX `ps` to 50 ms. A timed-out probe is
terminated and reaped; it remains unknown and cannot authorize cleanup.
Registrations with retained state continue to need authoritative evidence.
Empty historical
registrations remain in place and are hidden by the default stale filter instead
of being deleted. The focused stdio regression replaces `ps` with a marker script
and asserts that an empty historical registry starts no liveness probe, creates
no request files in stale instance directories and leaves retained job and
artifact files untouched.
