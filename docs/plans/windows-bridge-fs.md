# Windows bridge filesystem helper contract (bridge-fs v1)

Status: implementation contract, 2026-12-06 (integration revision 2). This
document is the wire and lifecycle agreement for the native helper.

Additive revision 2 closes the normal-store migration gaps without changing
any earlier operation: `instance_manifest` typed reads (bound and read-only
foreign), tick-driven durable primary-manifest heartbeat updates, optional
retirement proof publication on `drain`, native-script backup reads, and
explicit bounded chunk/identity guidance for 2 MiB journals. Revision 3 adds
read-only foreign-instance job/native/callback reads and inventories for
post-host-replacement recovery; no foreign mutation is exposed. It is intentionally stricter than
the Lua metadata reader it replaces: the helper never opens a caller-supplied
path, never invokes a shell, and never rewrites an existing insecure DACL.

## Invocation

The installed, already verified companion executable is launched by the
existing verified asynchronous PowerShell supervisor. The supervisor must pass
the arguments as an array (never through a command line parser) and must have
already validated the receipt, archive placement, generation, embedded build
identity plus bridge manifest digest, executable hash and PE architecture.

```
mcp-reaper bridge-fs --protocol 1 \
  --bridge-dir ABSOLUTE_PATH \
  --instance-id HEX32 --session-id HEX32 \
  --reaper-pid DECIMAL --reaper-start-filetime DECIMAL \
  --nonce HEX32
```

* Every flag is required exactly once. Unknown flags, duplicate flags and
  trailing arguments are usage errors.
* `--bridge-dir` must be an absolute local drive or UNC path. The helper walks
  it from the volume root with reparse-point rejection; it never repairs an
  existing DACL.
* IDs and the nonce are exactly 32 lowercase hexadecimal characters.
  `--reaper-pid` is a decimal `u32` in `1..=2147483647`.
  `--reaper-start-filetime` is the decimal Windows process creation `FILETIME`
  (`1..=u64::MAX`, at most 20 digits).
* The helper opens the exact process, requires
  `GetProcessTimes().creation == --reaper-start-filetime`, requires the process
  owner to be the current user, and holds the process handle with `SYNCHRONIZE`.
  A missing process, a reused PID, a foreign owner, or an unqueryable creation
  time is rejected before `ready.json` is published. The helper never sends a
  signal to, terminates, or otherwise controls the host process.
* The helper is Windows-only. On other platforms the subcommand fails closed
  with an explicit "unsupported platform" error and does not create files.

On success the helper also prints exactly one compact ready JSON line to
stdout after publishing `ready.json`; the file remains authoritative because
the supervisor may consume output asynchronously.

Exit codes: `0` drained or exact host ended; `2` usage; `3` bind/security
failure; `4` helper lock busy or protocol busy; `5` protocol/request failure.
The helper never kills itself to signal a host condition and never takes
ownership of the host process.

## Owned directory and pinned mailbox

The helper owns exactly this mailbox directory and nothing outside it for
protocol state:

```
<bridge>/instances/<instance>/bridge-fs-v1/<session>/
  helper.lock          private file; exclusive LockFileEx for helper lifetime
  request.slot         fixed-size pinned request slot
  response.slot        fixed-size pinned response slot
  ready.json           private atomic ready record
  heartbeat.json       private atomic acknowledgement of Lua ticks
  drained.json         private atomic drain/retirement record
```

`bridge-fs-v1` and the session directory are created with a protected DACL
granting only the current user and SYSTEM, with inheritable directory ACEs.
Existing directories and files are verified, never DACL-rewritten. The helper
holds both slot handles open for its lifetime with `FILE_SHARE_READ |
FILE_SHARE_WRITE` and **without** `FILE_SHARE_DELETE`; a cooperating Lua writer
can therefore read and write the slots but cannot obtain delete/rename access.
Lua opens the slot for `r+b` and must not request delete access (the native
default share mode may include `FILE_SHARE_DELETE` so the open remains
compatible with the helper's non-delete access mask; that share bit does not
grant the Lua handle delete access). If a slot is missing the helper creates it;
if it exists it must be a private single-link regular file with the exact fixed
size, otherwise the helper fails closed.

No arbitrary path string crosses the protocol. Directory names come from a
closed tree enum and file names from validated IDs plus fixed control names.
No alternate data stream, hard link, device, reparse point or junction is
accepted anywhere in the walk.

## Slot format

Both slots are `HEADER_BYTES + capacity` bytes. Integers are little-endian.
Request capacity is `2 MiB` (2,097,152 body bytes); response capacity is
`4 MiB` (4,194,304 body bytes). The header is 256 bytes:

| offset | size | field |
| --- | ---: | --- |
| 0 | 8 | magic `MCPBFS1\n` |
| 8 | 4 | protocol, must be 1 |
| 12 | 4 | header length, must be 256 |
| 16 | 8 | sequence, strictly increasing per helper session |
| 24 | 8 | body length |
| 32 | 4 | body CRC-32 (IEEE, reflected polynomial `0xEDB88320`) |
| 36 | 4 | header CRC-32 over all 256 header bytes with this field zero |
| 40 | 1 | kind: 1 request, 2 response |
| 41 | 1 | response status: 0 applied, 1 absent, 2 contested, 3 busy, 4 error, 5 draining |
| 42 | 2 | reserved, zero |
| 44 | 4 | reserved, zero |
| 48 | 32 | nonce, lowercase ASCII hex |
| 80 | 32 | request ID, lowercase ASCII hex |
| 112 | 144 | zero |

Publication is two-phase. The writer:

1. writes the complete body starting at offset 256 (a torn body is allowed and
   is never processed);
2. flushes/syncs so the body is fully written before the commit header;
3. writes the complete 256-byte header in one write at offset 0;
4. flushes/syncs.

The reader accepts a frame only when the header CRC, magic, protocol, kind,
capacity bounds, body CRC and header/body identity are all valid, and the
header is byte-identical when read again after the body. It never processes a
partial request. A request `sequence` at or below the last accepted sequence is
ignored. A retry after an unread response must therefore use the same request
ID with the next sequence (the replay rule supplies the prior ack); a late
retry that reuses the old sequence is harmless but produces no response. A gap
in sequence numbers is accepted; the envelope's `seq` must equal the header's
`seq`.

The helper writes responses with the same two-phase protocol. A Lua reader must
require response `kind=2`, the exact request `seq`, matching nonce and request
ID, then verify both CRCs and the stable header before acting. It must not poll
or parse JSON directly out of the slot mid-publication.

## Published records

`ready.json` is written atomically before the helper announces readiness:

```json
{"schema":"mcp-reaper-bridge-fs-ready-v1","protocol":1,
 "nonce":"<32hex>","instance_id":"<32hex>","session_id":"<32hex>",
 "build_generation":{"version":"0.1.5","source":{...},
                     "bridge_manifest_sha256":"<64hex or null>"},
 "host":{"process_id":1234,"creation_filetime":"<decimal>",
         "process_start_kind":"windows-creation-handle"},
 "helper":{"process_id":5678,"started_unix_ms":1800000000000},
 "mailbox":{"relative":"instances/<instance>/bridge-fs-v1/<session>",
            "request":"request.slot","response":"response.slot",
            "header_bytes":256,"request_capacity":2097152,
            "response_capacity":4194304}}
```

`heartbeat.json` exists only after a successful Lua tick:

```json
{"schema":"mcp-reaper-bridge-fs-ack-v1","protocol":1,
 "nonce":"<32hex>","instance_id":"<32hex>","session_id":"<32hex>",
 "acknowledged_unix_ms":1800000000000,"acknowledged_tick_seq":5,
 "helper_unix_ms":1800000000100,"stopping":false,
 "manifest_identity":"bfs1:...",
 "host":{"process_id":1234,"creation_filetime":"<decimal>"}}
```

`drained.json` is written only by the `drain` operation, before its ack:

```json
{"schema":"mcp-reaper-bridge-fs-drained-v1","protocol":1,
 "nonce":"<32hex>","instance_id":"<32hex>","session_id":"<32hex>",
 "reason":"shutdown|reload","writes_stopped":true,
 "drained_unix_ms":1800000000200,
 "host":{"process_id":1234,"creation_filetime":"<decimal>"}}
```

`ready.json` never implies host liveness by itself. The supervisor must
correlate it with the verified launch, and no consumer may treat a heartbeat
record as fresh unless it carries an `acknowledged_tick_seq` that Lua actually
observed in its own mailbox exchange.

## JSON envelope

Body bytes are UTF-8 JSON. Request:

```json
{
  "protocol": 1,
  "nonce": "<32hex>",
  "session_id": "<32hex>",
  "seq": 1,
  "request_id": "<32hex>",
  "op": "status|read_batch|write_batch|stream|settle_worker|discard_staging|tick|drain",
  "generation": {
    "instance_id": "<32hex>",
    "session_id": "<32hex>",
    "host_pid": 1234,
    "host_creation_filetime": "<decimal>"
  },
  "...": "op-specific members below"
}
```

`generation` must exactly equal the helper invocation. The helper additionally
checks the current instance manifest (`instances/<instance>.json`) before every
mutation: `instance_id`, `session_id`, `process_id`,
`process_start_kind == "windows-creation-handle"` and `process_start` must
match. A matching authoritative retirement record in
`retired-generations-v1/<session>.json` means this generation has stopped
writes; the helper exits without writing. A changed manifest session or
retired record also makes an old helper exit, so an old generation cannot
overwrite a newer heartbeat or record. `heartbeat_unix_ms == 0` is a stopping
generation: new mutations are rejected, but `drain` and `status` remain
available.

Response:

```json
{
  "protocol": 1,
  "nonce": "<32hex>",
  "session_id": "<32hex>",
  "seq": 1,
  "request_id": "<32hex>",
  "status": "applied|absent|contested|busy|error|draining",
  "result": {},
  "error": {"code": "invalid_request", "message": "bounded text"}
}
```

`status` is always present. `error` is present for non-applied outcomes (and
for a replay of a previously contested result). The header status must agree
with the JSON status.

A repeated request ID with byte-identical semantic payload (the body with the
`seq` member removed, serialized canonically) replays the earlier result
without repeating side effects. A repeated request ID with a different payload
is rejected as `contested` with code `request_id_conflict`. The replay table is
bounded to 512 entries; older entries are evicted, after which a late replay is
no longer guaranteed. A result larger than 64 KiB keeps its request-ID/digest
pin but not its body, so a same-payload retry re-executes that read-only
diagnostic instead of consuming unbounded memory. This is a bounded
duplicate-suppression cache, not an unbounded journal.

## Closed reference set

A read or write reference is one object; no `path` member exists.

| kind | required members | derived file |
| --- | --- | --- |
| `job_record` | `job_id` (65hex), optional `backup`, optional `instance_id` | `jobs/<job_id>.json[.previous]` |
| `job_sidecar` | `job_id`, optional `instance_id` | `jobs/<job_id>.mcp-artifact.json` |
| `artifact_file` | `artifact_id` (`art1_`+32hex), `name` | `artifacts-v1/<artifact_id>/<fixed name>` |
| `artifact_request` | `request_id` (32hex) | `artifact-requests-v1/<request_id>.json` |
| `edit_request` | `request_id` `[A-Za-z0-9_-]{1,128}`, `phase` `started|outcome|retiring`, optional `backup` | `edit-requests/edit-<lower id>.<phase>.json[.previous]` |
| `native_script` | `script_id` (65hex owned by instance), optional `backup`, optional `instance_id` | `native-scripts/<script_id>.json[.previous]` |
| `native_callback` | `script_id`, optional `backup`, optional `instance_id` | `callback-observations/<script_id>.json[.previous]` |
| `worker_control` | `job_id`, `name` `request|ready|sealed|progress|cancel|finished|error|worker_cleanup|worker_exit` | `artifact-workers-v1/<job_id>/<name>.json` (or `worker.exit`) |
| `worker_pcm_block` | `job_id`, `block` (0..=999999) | `.part` / `block-<n>.pcm` for streams only |
| `render_worker` | `token` `mcp-render-`+32hex | `render-workers-v1/<token>.json` |
| `retired_generation` | `session_id` | `retired-generations-v1/<session_id>.json` |
| `instance_manifest` | optional `instance_id` (default bound instance) | `instances/<instance_id>.json`, read-only |

`artifact_file.name` is one of `record`, `record_temp`, `staged`,
`reservation`, `payload`, `payload_part`, `render_copy_active`,
`render_copy_script`. Their fixed names are `record.json`, `record.json.tmp`,
`staged.json`, `reservation.json`, `payload`, `payload.part`,
`.render-copy-active`, `.render-copy.ps1`. Only `record`, `record_temp`,
`staged`, `reservation`, `payload` and `payload_part` are valid write
destinations; the private render-copy control files are read-only to the
protocol. `worker_control` maps to `<name>.json` except `worker_exit` maps to
`worker.exit`; `worker_exit` is read-only.

An `inventory` reference is `{"kind":"inventory","tree":"<tree name>"}` and
returns only the direct entries of that whitelisted tree previously opened by
the bridge. For the two nested trees it may carry the typed child:
`{"kind":"inventory","tree":"artifacts-v1","artifact_id":"art1_..."}` or
`{"kind":"inventory","tree":"artifact-workers-v1","job_id":"..."}`. Tree names
are `jobs`, `artifacts-v1`, `artifact-workers-v1`, `artifact-requests-v1`,
`edit-requests`, `native-scripts`, `callback-observations`,
`render-workers-v1`, `retired-generations-v1`. The `jobs`, `native-scripts`
and `callback-observations` inventories accept optional `instance_id` for a
read-only foreign-instance view. `{"kind":"inventory","tree":"instances"}`
enumerates only valid 32hex instance directories below the held same
`instances` root.

### Foreign-instance read scope

`job_record`, `job_sidecar`, `native_script`, `native_callback`, and the three
inventories above accept optional `instance_id` (32 lowercase hex). The default
is the bound instance. A supplied foreign scope is read-only: it opens the
foreign instance directory below the same held private `instances` root and
applies the same private-owner/DACL, reparse/junction, hardlink, ADS and
bounded-read checks as the local instance. A job/script ID prefix must equal
the supplied `instance_id`; a mismatch or malformed ID is rejected. The
envelope nonce/session/generation remains bound to the current acting helper.
Any write, reserve or stream reference carrying `instance_id` is rejected
before opening a path, even if the value is syntactically valid; there is no
cross-instance write, delete, reserve or stream capability. Foreign
`instance_manifest` reads remain supported independently.

## Operations

Instance-level operations (`tick` and the optional retirement component of
`drain`) are implicitly bound to the invocation generation and therefore carry
no job or project owner. Every job, worker and artifact mutation still requires
the full four-field `owner`; Lua must not invent placeholder job/project IDs for
the instance heartbeat or retirement proof.

### `read_batch`

```json
{"refs":[{"ref":{...},"offset":0,"max_bytes":262144,
          "expected_identity":"optional opaque token"}],
 "inventory_limit":512}
```

At most 16 references, at most 1 MiB decoded bytes total, at most 256 KiB per
reference, and at most 512 inventory entries per reference. `instance_manifest`
without an `instance_id` reads the bound primary registry record;
`instance_manifest` with a valid foreign `instance_id` is a read-only legacy
recovery view and can never be a write target. Native-script, edit-request and
retirement records use the same `offset`/`max_bytes`/`identity` slicing in
bounded chunks (up to the 2 MiB journal contract); the caller must compare the
opaque identity across all chunks. A result is
`{"reads":[{"status":"ok","bytes_hex":"...","size":N,"offset":N,
"identity":"bfs1:..."} | {"status":"absent"} |
{"status":"contested","error":{...}}, ...]}`. `bytes_hex` is lowercase hex so
Lua 5.4 needs no binary/JSON escaping or base64 decoder. Identity tokens are
opaque, stable for one file identity (`volume, file index, size, creation,
last-write`), and are revalidated before and after the read. A supplied
`expected_identity` that differs returns `contested` and no bytes. Journals up
to 2 MiB are read in bounded chunks by the caller; the helper never allocates
by an untrusted length.

### `write_batch`

```json
{"owner":{"instance_id":"...","session_id":"...","project_id":"...","job_id":"..."},
 "entries":[{"ref":{...},"mode":"create_new|replace","data_hex":"...",
             "expected_identity":"optional token"}]}
```

At most 8 entries and at most 512 KiB decoded bytes total. `owner` must name
the bound instance and session; `project_id` is 32hex and `job_id` is the
instance-prefixed 65hex job ID. Job and worker references must also have
`owner.job_id == ref.job_id`. Every write is published atomically: a private
same-directory temporary file is written, flushed with `FlushFileBuffers`,
renamed through a held directory handle with no-replace (`create_new`) or
replace, the destination is synced, and the directory is synced. The ack is
returned only after both syncs. `replace` also rejects an existing destination
whose private ACL/link/ADS checks fail; it never repairs an unsafe file.
`create_new` on an existing destination returns `contested` with
`code=already_exists` and leaves it untouched. `expected_identity` is checked
immediately before publication; a mismatch returns `contested` with
`code=identity_conflict`. Line endings and JSON shape of existing public
records are unchanged.

### `reserve_dir`

```json
{"mode":"create_new|ensure",
 "ref":{"kind":"tree","tree":"artifact-requests-v1"} |
       {"kind":"artifact_dir","artifact_id":"art1_..."} |
       {"kind":"worker_dir","job_id":"..."} |
       {"kind":"render_dir","token":"mcp-render-..."},
 "owner":{...}}
```

Creates a private current-user/SYSTEM directory through the held parent handle
and returns `{"status":"applied","created":true|false,"identity":"bfs1:..."}`.
`tree` supports `ensure` only. `render_dir` requires `create_new`, a current
owner and a token of `mcp-render-` followed by 32 lowercase hexadecimal digits.
It reserves `<token>.transaction` in the current instance directory.
`artifact_dir` and `worker_dir` require the
exact `owner`; the worker job must equal `owner.job_id`. `create_new` on an
existing directory returns `contested` with `code=already_exists` and leaves it
untouched, so artifact staging reservation remains exclusive. `ensure` opens a
private existing directory and reports `created=false`, or creates it if
absent. Only the closed `tree` names above are accepted; no path is supplied.

### `stream`

```json
{"stream_id":"<32hex>","action":"create|append|seal|abort",
 "mode":"replace|create_new",
 "ref":{"kind":"worker_pcm_block","job_id":"...","block":0} |
       {"kind":"artifact_file","artifact_id":"art1_...","name":"payload_part"} |
       {"kind":"job_record","job_id":"..."},   // any writable typed file ref
 "owner":{...},"offset":0,"expected_bytes":123,
 "expected_identity":"optional token","data_hex":"..."}
```

`worker_pcm_block` creates `<name>.part` and seals `block-<n>.pcm`;
`artifact_file/payload_part` creates `payload.part` and seals `payload`.
Every other writable typed file ref creates
`<final-name>.<session>.tmp` in the same directory and seals that temporary
name onto the final record with the selected `mode` (`replace` by default for
metadata, `create_new` required for PCM/payload streams). This is how a 2 MiB
metadata journal is written in bounded chunks without a bulk PowerShell call.
`create` records an immutable owner (and optional expected target identity).
`append` requires the exact next `offset`, at most 64 KiB per call; it acks
after writing to the file but before durability is claimed. `seal` revalidates
the expected identity, the final offset and no-replace conflicts, flushes the
file, renames the temporary file onto the final name, syncs the destination and
directory, and acks durable. `abort` deletes only the helper's unpublished
temporary file. At most 16 open streams and 1 GiB per stream. A helper exit
closes handles and leaves any unsealed temporary file for the owning job
cleanup; the protocol never claims it was durable.

### Render-copy residue allowlist (v1)

The reviewed Windows artifact inventory accepts the private
`.render-copy.ps1` staging helper only when all of these hold:

* `.render-copy-active` is absent;
* `reservation.json` is an exact `version=1` reservation for this artifact,
  `producer_kind == "render_copy"`, with the exact owner;
* a token-bound `staged.json.<32hex>.tmp` terminal result exists, its token
  matches its name, and its `result` is one of `copied`, `path_denied`,
  `source_changed`, `cancelled`, `deadline` or `io`.

The render helper publishes that result before removing the active marker, so
an interrupted Lua cleanup can leave the script behind only after payload
writes have stopped. An active marker, a non-render reservation, a missing or
malformed terminal result, and any unrelated entry all pin the artifact. The
persistent helper's `discard_staging` applies the same condition; it does not
become a generic unknown-file cleaner. Non-artifact metadata directories remain
intentionally pending in the Windows backend.

### `settle_worker`

```json
{"action":"probe|cleanup","job_id":"...","owner":{...},"unlaunched":false}
```

`probe` returns the bounded entry inventory and whether `.worker.lock` is free,
held or absent; it does not modify anything. `cleanup` revalidates the exact
owner, requires either a matching `worker-cleanup.json` proof or a matching
`request.json` plus a decimal `worker.exit` in `0..=255`, opens
`.worker.lock` and holds a nonblocking exclusive `LockFileEx` through the
cleanup, accepts only the fixed worker entries, deletes them only while their
captured file identity still matches, then removes the directory. A held lock
returns `busy` and deletes nothing; an unknown or malformed entry returns
`contested` and retains everything. No process is probed or killed here.

### `discard_staging`

```json
{"artifact_id":"art1_...","owner":{...}}
```

Only an artifact directory with no `record.json` and either no entries at all
(an empty reservation) or at least one matching `staged.json` /
`reservation.json` owner proof can be removed. Entries are limited to `payload`,
`payload.part`, `staged.json`, `reservation.json`, and the two metadata `.tmp`
forms with 32hex suffixes. A live `.render-copy-active` entry is treated as
unknown staging evidence and retained. Malformed, foreign or unknown entries
return `contested` and are retained. Each unlink is bound to the captured file
identity. The artifact directory and its parent are synced after removal.

### `tick`

```json
{"tick_unix_ms": 1800000000000, "tick_seq": 5}
```

`tick_seq` is monotonic per helper session. The helper durably updates the
bound primary `instances/<instance>.json` heartbeat from the acknowledged Lua
tick, preserving every other canonical field and requiring the exact bound
instance/session/host creation identity. It then writes `heartbeat.json`; it
has no autonomous heartbeat timer. A positive tick may not move backwards or
resurrect a stopped (`heartbeat_unix_ms == 0`) generation. A stale or
future-dated tick is rejected. `tick_unix_ms == 0` is the explicit Lua stopping
heartbeat: it is accepted only through the stopping fence, and all later
mutations are refused except `drain`/`status`. Thus a live helper alone can
never make the bridge look alive, and an old tick cannot overwrite a newer
acknowledged heartbeat. This operation has no job/project owner; it is an
implicitly bound instance-level operation.

### `drain`

```json
{"reason":"shutdown|reload",
 "retire_generation_reason":"shutdown|bridge_replaced"}
```

`retire_generation_reason` is optional and additive. When present, the bound
manifest must already carry the acknowledged stopping heartbeat
(`heartbeat_unix_ms == 0`); the helper then durably writes the canonical
`retired-generations-v1/<session>.json` proof (version 1, exact instance,
session, process ID/creation/kind, `retired_unix_ms`, `writes_stopped=true`,
reason) without requiring a job/project owner. It never overwrites a differing
proof and never resurrects a stopped generation. It then writes `drained.json`
(`writes_stopped=true`, exact session, nonce, host identity, reason), syncs it,
returns the `draining` acknowledgement, and exits. It accepts no mutation after
the drain request. A `drained.json` already present for the session makes a
later helper startup fail closed (`busy`) rather than resurrect the mailbox; a
reload must use a new bridge session. Without a retirement reason the helper
leaves the Lua-owned generation proof untouched.

### `status`

Returns the ready generation data, mailbox sizes, host identity, current
sequence, tick state and `writes_stopped`.

## Errors and limits

Codes: `invalid_request`, `unsupported_platform`, `unsafe_destination`,
`not_found`, `contested`, `identity_conflict`, `already_exists`, `busy`,
`draining`, `protocol`, `too_large`, `stale_generation`, `host_gone`, `io`.
Errors never include an absolute path, command line or raw OS security data.

Hard bounds: 2 MiB request body, 4 MiB response body, 16 read refs, 8 write
entries, 512 KiB write bytes per batch, 1 MiB read bytes per batch, 256 KiB per
read, 512 inventory entries, 16 streams, 1 GiB per stream, 64 KiB per stream
append, 4096 worker entries and 32 artifact staging entries. Exceeding a bound
returns `error` or `contested`; it never truncates a record. The complete write
batch is shape/size/reference preflighted before the first mutation, so a
malformed or oversized batch applies nothing. A validated write batch is not
transactional across entries: each entry
has its own durable ack and a later entry failure does not roll back earlier
acks. The Lua caller must keep the claimed MCP request pending until it reads
the corresponding durable ack.

## Explicit limitations

* This is a same-user cooperating-writer security model. A same-user process
  can still open non-slot files directly; the helper's guarantees are against
  path substitution, reparse/ADS/hard-link tricks, stale generations, slot
  replacement and accidental torn reads, not against a malicious same-user
  debugger or arbitrary code already running as that user.
* CRC-32 detects corruption/torn publication, not deliberate forgery. The
  nonce/session/generation checks authorize the cooperating bridge session;
  there is no cryptographic MAC.
* The replay table is in-memory and bounded; dedup across a helper restart is
  limited to the durable effects of the target operation (for example
  `create_new` returns a conflict).
* Streaming `append` acks written data, not durability. Only `seal` claims a
  durable file publication.
* The helper does not reclaim Lua/POSIX-owned job/request residue beyond the
  explicit `settle_worker` and `discard_staging` operations. Its own mailbox
  (`bridge-fs-v1/<session>/` including the pinned slots, lock, ready, heartbeat
  and drained records) is deliberately left for the bridge supervisor/Lua
  owner to remove after helper exit; the helper never removes pinned slots
  while running. This is an explicit external-cleanup boundary, not a generic
  metadata GC. Unknown bridge-owned supervisor/exec files and non-artifact
  metadata trees are not deleted by this helper.
* `settle_worker` creates a private `.worker.lock` if cleanup is requested for
  a worker directory that has none, so it can hold the same kernel lock during
  the cleanup. A cleanup with launch evidence but no exact owner proof remains
  `contested` and is not removed.
* No REAPER launch, project mutation, undo access or DSP work happens in the
  helper. HTTP/process supervision and generation retirement proof ownership
  remain outside this contract.
