# Artifact tools

These tools expose immutable private snapshots of rendered audio, packed MIDI and bounded pre-FX waveforms. The store and job projection are implemented; the native qualification packets remain open. This guide documents the shipped tool contracts only.

- [Public tool schemas](../schemas/artifact-tools.json)
- [Planned operation and artifact schemas](../schemas/planned/artifacts/operations.schema.json)
- [Lifecycle and workflow implementation plan](plans/artifacts-workflows.md)

## Status and platform boundary

The private artifact store has POSIX and native Windows backends. Both reject
unsafe filesystem entries and use exclusive operating-system locks. Windows
uses file handles, private ACLs, reparse-point checks and file identities rather
than POSIX modes and descriptors. The Windows worker also implements native
locking and private-file operations. These implementations do not by themselves
qualify a REAPER capture, verified helper launch, or complete native workflow.
See [Windows validation](windows-validation.md).

Windows maintenance retires artifacts, expires leases, cleans artifact staging
and tombstones, and reclaims fully settled dead instances. Unlike the POSIX
janitor, it does not reclaim non-empty request, job, worker, edit-request,
native-script, callback or render-residue directories. Those entries pin
instance cleanup and are reported pending rather than deleted on weaker
evidence. Unknown or contested entries remain pinned on both platforms.

Artifact tools are shipped surfaces, but no claim is made that the full workflow matrix, native audio/MIDI sources, interruption cases or every target has been qualified. Those remain review and native-qualification gates.

## Worker provisioning and fallback

Typed waveform export requires a verified artifact worker. Without one, or when
the installed worker/target/protocol/build does not verify, the typed waveform
request returns `worker_unavailable`; it does not silently switch to a different
DSP path.

The older large-analysis path (`start_audio_analysis`) is different: when the
companion is absent, mismatched or unsupported, it falls back to the existing
bounded cooperative implementation with the legacy result shape and its existing
caller/default deadline semantics. A companion worker is optional for that
legacy path.

The worker executable is discovered only through a verified manifest:

- **Installed pair:** `Scripts/mcp-reaper/artifact-worker.json` beside the Lua
  modules, owner `mcp-reaper-install`, install ID and canonical resource
  identity, executable path `bin/mcp-reaper[.exe]` relative to that manifest, and
  a private receipt bound to the main install receipt (install ID, resource
  identity, manifest/binary digests and source identity).
- **Documented archive pair:** `/archive/artifact-worker.json` at the parent of
  `/archive/bridge/`, owner `package-archive`, executable path `mcp-reaper`
  relative to the manifest.

No environment variable can redirect the worker executable. Installation is an
explicit `--companion` opt-in; a Lua-only default installation provisions no
helper. Before launch the bridge verifies the manifest kind/schema, protocol 1,
bridge version, target, relative path containment, regular non-link ownership,
size, SHA-256, architecture, owner and embedded build identity. The embedded
identity supplies the exact source-tree SHA-256, base commit and truthful dirty
flag; `source_commit` alone is only a base commit, not exact source. A legacy
binary without embedded identity is not executed; it falls back only where the
legacy path permits it. A mismatch is never executed.

Worker cancellation uses separate confirmed-exit grace periods: TERM and KILL
are requested after bounded waits, and the bridge allows up to 8 seconds for
confirmed exit/publication before reporting loss or cancellation. Worker
`finished.json`/`error.json` messages are validated; metrics must contain
exactly one row per channel, and a meaningful worker error is preferred over a
generic exit diagnosis.

## Targets, sessions and IDs

Artifact tools require an explicit instance and project:

```json
{
  "target": {
    "instance_id": "INSTANCE-ID-FROM-LIST-INSTANCES",
    "project_id": "PROJECT-ID-FROM-LIST-PROJECTS"
  }
}
```

They also require `expected_session_id`, the 32-lowercase-hex session ID returned by `list_instances` for the same live bridge. A missing, replaced or foreign session is rejected even if the project path or tab index matches.

| Identity | Form |
| --- | --- |
| Instance/session/project | 32 lowercase hexadecimal characters |
| Artifact ID | `art1_` followed by 32 lowercase hexadecimal characters |
| Lease ID | `lease1_` followed by 32 lowercase hexadecimal characters |
| Job ID | 32-hex instance ID, `-`, 32-hex job suffix |

The producing job's ID prefix is its instance ID. No artifact operation accepts a caller-supplied filesystem path.

## Tool summary

| Tool | Inputs | Result |
| --- | --- | --- |
| `start_artifact_export` | `expected_session_id`, `request_id`, `expected_revision`, optional `deadline_seconds`, `source` | Job identity; poll with `get_job`. |
| `open_artifact` | `expected_session_id`, `artifact_id` | `artifact`, `lease_id`, `lease_expires_unix_ms` |
| `renew_artifact` | `expected_session_id`, `artifact_id`, `lease_id` | Extended `lease_id` and `lease_expires_unix_ms` |
| `read_artifact` | `expected_session_id`, `artifact_id`, `lease_id`, `offset_bytes`, `limit_bytes` | `artifact_id`, `offset_bytes`, `total_bytes`, lowercase `data_hex`, `eof` |
| `release_artifact` | `expected_session_id`, `artifact_id`, `lease_id` | `released:true` |

`start_artifact_export` is asynchronous. It returns a `job_id`; use the existing `get_job`, `list_jobs` and `cancel_job` tools for lifecycle, results and cancellation. `request_id`, `expected_session_id`, `expected_revision` and the canonical arguments form a replay key so a retry can reconcile an existing job instead of starting another producer.

`expected_revision` is the current **project** revision. The bridge revalidates it before capturing or copying, and the producer aborts unpublished staging if the originating project changes or closes.

## Export sources

`source` is one of:

| Kind | Required fields | Notes |
| --- | --- | --- |
| `render` | `render_id` (legacy verified render GUID) | The source record, original digest, size and live project must still match. An oversized legacy render is rejected with `limit`; the original user file and legacy GUID are never changed. |
| `midi` | `take_guid` | Captures one packed MIDI take as an immutable copy. The take's revision is checked around the snapshot. |
| `waveform` | `source`, `start_seconds`, `frame_count`, `sample_rate_hz`, `channels`, `bins` | Bounded pre-FX min/max F32LE waveform. `source` is `{track_guid,origin:"project_seconds"}` or `{take_guid,origin:"take_accessor_seconds"}`. |

Waveform and export bounds:

- `deadline_seconds`: greater than 0 and at most 600; default 600.
- Waveform `frame_count`: 1 through 33,554,432 frames.
- `sample_rate_hz`: 8,000 through 192,000.
- `channels`: 1 through 8.
- `bins`: 1 through 65,536, and not more than frames.
- `start_seconds`: -1,000,000,000 through 1,000,000,000 accessor seconds.
- Capture bytes are `8 × frame_count × channels`; waveform bytes are
  `8 × bins × channels`. The **combined capture + waveform reservation** must
  not exceed 268,435,456 bytes (256 MiB). Capture alone is also bounded by the
  same value.
- A producer captures one block per deferred turn (at most 1,024 frames / 4,096
  scalar samples), with at most two unacknowledged blocks.
- Typed waveform admission uses a conservative feasibility budget:
  `block_frames = min(1024, floor(4096 / channels))`,
  `turns = ceil(frame_count / block_frames)`, and
  `estimated_capture_seconds = turns × 0.05`.
  The estimate must be at most 480 seconds, reserving 120 seconds of the
  600-second job deadline for final DSP, hashing and publication. The two
  unacknowledged blocks are storage backpressure, not additional throughput.
  For example, 9,830,400 frames is 9,600 turns and 480 seconds (accepted);
  9,830,401 frames is 480.05 seconds and is rejected with typed `limit`.
  This is a conservative admission estimate, not a guarantee of native
  qualification or real-time performance on a given host.

### Worker storage during capture

The private, disk-backed directory
`<bridge>/instances/<instance>/artifact-workers-v1/<job-id>` holds the worker
lock, launch and exit records, request, ready, cancellation, seal, terminal
records and `progress.json`. BulkActivity observes that same progress file.
Progress is a live heartbeat with atomic replacement on POSIX. The worker
appends accepted audio to `input.part`, syncs it after sealing and verifies
the captured bytes before publishing results. Waveform staging and durable
artifacts also stay on disk.

On Linux, the bridge can send intermediate capture updates through a private
memory queue. The publisher atomically replaces the job journal on disk.
While a write is pending, the bridge keeps only the latest update and shows
the last acknowledged progress. Capture reaches 100% before sealing, even
when the worker acknowledges its last block immediately. Cancellation and
deadline checks continue while the journal catches up.

On Linux the verified supervisor enables an optional private worker-owned
memfd for transient PCM only. Its size is sealed at 131,162 bytes per worker
(64 bytes of identity plus two slots of 13 bytes of framing and up to 65,536
bytes of audio each). Typed blocks still carry at most 32,768 bytes. Legacy
inline capture may use the full slot. Reuse requires an acknowledgement
for the exact sequence.

The Linux runner and one-use handoff record live in the private instance
directory outside the worker job. The launcher reserves both files
exclusively and retains open handles through cleanup. The supervisor links
the staged record to its final name without replacing an occupied path.
The pinned reader waits for a trailing newline confirming publication.
Cleanup checks the original device, inode and link count before removing
either file. It leaves contested names alone, including after failed launches.

The supervisor passes a fresh secret to
the verified child. It opens the child's offered memfd nonblocking and
checks the file type, name, seals, ownership, permissions, size and secret.
The bridge checks the supervisor's pinned inode via procfs and checks the
secret on its own open handle before writing. Neither `worker.pid` nor
`ready.json` supplies the bridge with a PID, path or secret.

If memfd setup is unavailable, the worker can instead reserve a private
0600 disk file in the instance directory before readiness. It uses the same
two slots and secret checks. The worker checks the reservation against its
open file and unlinks it before acknowledging block zero, or on earlier
worker teardown. Both modes release storage when the last handle closes. A denied or
ambiguous descriptor open, altered offer or conflicting job block aborts
capture. The portable `block-<n>.part` to `block-<n>.pcm` protocol remains
available to other platforms and standalone producers. Cancellation,
deadline, quota and verification requirements apply to all transports.

## Leases, reads and limits

Only a committed artifact can be opened. A lease is scoped to one live instance, session and project. MCP reconnects may reuse a lease on the same live bridge generation; a bridge restart, project closure or session replacement ends it.

| Limit | Value |
| --- | --- |
| Payload per artifact | 256 MiB (268,435,456 bytes) |
| Waveform capture + output reservation | 256 MiB combined |
| Instance payload capacity | 1 GiB |
| Ready plus staging artifacts | 64 |
| Active producers | 2 |
| Simultaneous leases per artifact | 16 |
| Initial artifact retention | 1 hour after publication |
| Lease duration | 5 minutes |
| Renewal | 5 minutes from renewal, capped at 24 hours after publication |
| Range read chunk | at most 65,536 bytes per call |
| `data_hex` response bound | 131,072 hexadecimal characters |
| Staging TTL / tombstones | 24 hours |

`read_artifact` returns an exact half-open range. `offset_bytes` is 0 through 268,435,456; `limit_bytes` is 1 through 65,536. `eof:true` means the returned range reached `total_bytes`. Bytes are lowercase hexadecimal, including `00` and `ff`; the response never contains a filesystem path. Zero-byte artifacts are valid and return an empty `data_hex` with `eof:true`.

`release_artifact` is idempotent for recently released tokens in the same live session. An older or foreign release may return `unavailable`.

## Job projection

`start_artifact_export` creates a managed job. The bridge captures and stages private bytes in the job; `get_job` and `list_jobs` perform the public projection:

1. While the job is incomplete, any staged descriptor is not a readable artifact.
2. If both the terminal response and the matching job journal report successful completion, the staged descriptor is replaced by the committed `artifact` table in `job.values` and the job state remains successful.
3. If the job was cancelled, lost, failed or lacks matching terminal evidence, the staged entry is removed, the job is marked `failed`, `artifact_error` carries the typed `{code,message}` failure and the existing `error` text is set when empty.
4. A status read can be a successful MCP result while the observed job state is `failed`, `cancelled`, `lost` or `expired`. Inspect `state`, `artifact_error`, `values`, `log` and `error`; do not infer success from `isError` alone.

Committed artifact records contain `version`, `artifact_id`, `owner`, `created_unix_ms`, `expires_unix_ms`, `byte_count`, `sha256` and a format object. `sha256` is over the exact immutable payload bytes.

## Errors and uncertainty

Artifact rejections use the typed operation envelope returned by the server:

```json
{
  "operation": "read_artifact",
  "error": {
    "code": "unavailable",
    "message": "The artifact is unavailable."
  }
}
```

A pre-dispatch rejection is an MCP error (`isError:true`) with that complete object in `structuredContent` and the message in text content. Error codes are:

`invalid_request`, `unavailable`, `range`, `limit`, `quota`, `path_denied`, `source_changed`, `worker_unavailable`, `worker_lost`, `deadline`, `cancelled`, `io`, `corrupt`, `unsupported_format`.

Local range/lease operations do not mutate the project. A foreign, missing, retired or cross-session artifact reports `unavailable` without exposing a path. Invalid offsets are `range`; an oversized payload/read or reservation is `limit`; capacity exhaustion is `quota`; broken private integrity is `corrupt`.

A transport timeout after `start_artifact_export` has been written is uncertain. Retain any returned `job_id`; otherwise reconcile the same `request_id` and canonical arguments against the job journal before retrying. Do not start a second producer on an unconfirmed outcome. `cancel_job` is the cancellation route for a managed export; cancellation does not publish partial staging.

## Qualification boundaries

The following remain native/provider/manual evidence work, not claims made by the tool schema:

- real-host capture and readback for render, packed MIDI and waveform sources;
- independent decoding/hash comparison and source-mutation races;
- cancellation, client disconnect, bridge restart, project closure and worker death;
- filesystem security and range behavior on each target OS;
- Windows live-host store/worker integration and complete non-artifact metadata cleanup;
- workflow qualification that requires audio/MIDI hardware, plug-in UI, a particular extension or an operator.

The planning contracts and failure cases are in [the artifact plan](plans/artifacts-workflows.md). Passing offline schema tests does not qualify a native artifact workflow.
