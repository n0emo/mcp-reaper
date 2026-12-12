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

`read_instances` in `crates/transport/src/lib.rs` reads bounded manifests with
`O_NOFOLLOW` on Unix and validates IDs, session labels and versions.
`list_instances` adds an in-memory stale filter after that read.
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

## Linux request routing

The configured bridge spool remains the location for heartbeats, instance
registration, inventory, jobs, receipts, journals and artifacts. The public
`spool_directory` still names the disk instance directory. Shared memory
holds transient request and response files and private staging slots for
the Linux publisher. Discovery always reads the disk manifest.

On Linux the bridge tries once at startup to create a new mode-0700 directory
at `/dev/shm/mcp-reaper-v1-<instance_id>-<session_id>-<dev>-<ino>`.
The last two components are the decimal device and inode numbers of the
disk instance directory. The bridge never adopts an existing directory.
Success adds `"request_transport":"linux-shm-v1"` and the queue's own
`request_queue_dev` and `request_queue_ino` as decimal strings to the disk
heartbeat. Each bridge reload gets a new session ID.

The bridge holds the directory open and uses its verified Linux descriptor
for enumeration, claims and replies. A random private marker under `.active`
lets it detect displacement of the public name. If either guard lookup
fails, the bridge stops servicing that volatile queue, including deferred
replies. Subsequent heartbeats omit the queue identity but retain the mode
so clients continue to tag disk requests with the selected session.

The bridge waits for the initial disk registration. With a private queue,
one Perl child then mirrors heartbeat observations to disk. Each subsequent
tick writes a sequence, timestamp and queue status to the pinned tmpfs
slot. The child checks the duplicated sample and coalesces updates while
disk I/O is blocked. It uses the bridge's observed time, never its own
publication time. An idle publisher cannot extend liveness. The existing
10-second expiry and five-second future tolerance still apply.
Only a successful manifest rename acknowledges that sequence. This is
an atomic visibility acknowledgement with no power-loss durability claim.
If another tick arrives during staging, the writer can finish the older
observation while it is fresh and the queue identity and routing still
match. It then samples the latest tick. An expired sample, a displaced
queue advertisement or a pending stop cannot extend the heartbeat.

The publisher locks the disk instance directory for registration and each
atomic manifest replacement. It keeps the last published inode open and
checks it under that lock before any further write, including a stop.
A successor's registration changes the inode, fencing the old writer even
when the host PID and start time are unchanged. A disk-only Linux pump
takes the same lock for registration, subsequent commits and stop. Shutdown joins the
publisher after it writes a zero heartbeat or observes a takeover.
The bridge requires a positive drain before claiming generation retirement.
An inode change alone does not establish takeover. The publisher must
verify a private replacement manifest for the same instance and spool
with a different valid session ID. Missing files, failed identity checks,
malformed records and skipped stop writes leave retirement unconfirmed.

The supervisor waits for the capture process to acknowledge its lock
and decoder setup before registering a live manifest. If startup fails,
the supervisor removes its own files and reports
whether it exited before publishing anything. Only a confirmed unpublished
startup (or failure to spawn) permits a switch to the disk publisher.
The pump releases its old queue handle before switching. After registration
it checks both child PIDs and process start times and tracks the timestamp
of the last acknowledged rename. A publication failure or expired
acknowledgement pauses new request claims and logs a diagnostic. Job
advancement and cancellation cleanup continue. A stalled writer can catch
up from a fresh observation. A dead writer or ambiguous startup requires
a bridge reload, preventing a second writer from racing the first.

A trusted private sync callback installed before first publication selects
the synchronous disk publisher. The callback must succeed before the locked
rename, including during stop. Installing a callback on an active mirror
is rejected without changing the advertised durability. Reload the bridge
to select a different publication mode.

A separate child publishes internal capture progress. It and the heartbeat
publisher use independent shared locks, so routine writes can overlap.
Registration, stop and revocation barriers take the exclusive lock.
The capture slot holds one full job snapshot. The writer validates the
live session, running job and increasing progress before atomically replacing
`jobs/<job_id>.json`. A matching acknowledgement exposes the submitted
public snapshot. Cancellation fences pending writes, and capture flushes
the latest update before publishing `sealed.json`.

Shutdown disables deferred replies and verifies the original queue identity
before removing the guard and attempting to remove the empty directory.
If requests or replies remain, each client cleans up only its own files.
The last client retries empty-directory removal after verifying that the
path still names its pinned device and inode.
On parent exit the surviving publisher also attempts cleanup. It unlinks
only its own pinned files and removes only identity-matched empty
directories. Pending requests, replies and replacement trees are left alone.

An explicit instance target reads only its own manifest. Automatic selection
still enumerates the registry. For a fresh registration the Rust client
checks the advertised Linux PID and process start ticks against `/proc`.
It derives the queue name from two 32-character lowercase hexadecimal IDs
and its own instance directory metadata, ignoring any supplied path.
Copying a live manifest into another spool cannot route to the original queue.
It requires a real, root-owned sticky `/dev/shm` and opens the queue without
following symlinks. The opened directory must match the advertised device
and inode, be on tmpfs, be owned by the client's effective UID and have
mode 0700. The client keeps that directory
descriptor open through reply validation and request cleanup.

Older bridges use the existing `v2` disk transport. When a client selects a
session advertising `linux-shm-v1` but cannot publish to its volatile queue,
it uses `v3-<session_id>-<pid>-<timestamp>-<sequence>.req` on disk. A
replacement bridge rejects a mismatched session at claim time, before
dispatch, even when the process and instance IDs are unchanged. Older
bridges ignore these tagged requests. The atomic rename to `.req` commits
the choice. A lost reply or timeout never triggers a second submission.
A mutating call may have taken effect even when the client has no response.

Older clients and startup probes can keep submitting directly to disk.
When both queues are enabled, each is eligible on every defer turn, even
immediately after an empty scan. Each can scan up to 32 file indices per
turn and resumes unfinished scans on the next visit. The first claim
attempt ends polling for that turn and gives the other queue priority on
the next turn. Replies always use the directory of the claim, including
deferred edit replies. Without a volatile queue the previous polling
schedule applies.
