# Artifact lifecycle fixtures

`tests/artifact_lifecycle.rs` drives the shipped Lua producer through
`produce.lua`, then uses the real `src/artifacts.rs` store or the compiled
`mcp-reaper` binary. No handcrafted `staged.json` record and no native REAPER
process is used.

## Producer driver

`produce.lua` loads `bridge/mcp_reaper_json.lua`,
`bridge/mcp_reaper_track_common.lua`, `bridge/mcp_reaper_runtime_store.lua` and
`bridge/mcp_reaper_artifacts.lua` with a fake REAPER API boundary. It writes a
JSON result file for the Rust test.

Modes:

| Mode | Production path exercised |
| --- | --- |
| `begin` | `begin_sink` durable reservation and private `payload.part` |
| `abort` | `Writer:abort` owned-file/directory removal |
| `finish` | direct binary finish and `staged.json` |
| `binary_job_complete` | `attach_job_api` begin/append/finish, then `finalize_job(completed)` |
| `binary_job_failed` | `attach_job_api` then `finalize_job(failed)` |
| `digest_mismatch` | staged `expected_sha256` differs from the actual payload |
| `abort64` | 64 begin/abort cycles, then one more begin |
| `deferred64` | 64 deferred finishes, then one more begin |

The driver also accepts `--instance`, `--session`, `--project`, `--job`,
`--artifact`, `--bytes`, `--count` and `--keepalive`.

`write_job.lua` is the only authoritative journal writer used by the compiled
MCP tests. The Rust test supplies a JSON record template plus root/instance/
session, starts this child with umask 022, and the fixture calls the shipped
`mcp_reaper_runtime_store.lua::store.write_job`. Rust never creates or chmods
the journal; it asserts the production writer produced mode `0600` and preserves
the original bytes through projection and fresh-process replay.

The legal large-journal case writes a 16 KiB log and a 128 KiB wire value through
that production writer, then reads/projects it through compiled MCP and verifies
startup maintenance can consume the same journal. A record whose serialized
journal exceeds the production 2 MiB bound must be rejected by `store.write_job`
without publishing a journal.

For compiled-MCP projection and sidecar replay, the Rust test passes
`--keepalive 1`. The production Lua store first publishes a real heartbeat with
its own PID/start identity, the requested mode writes its result JSON, and the
child then blocks reading one stdin line. Result JSON is written to a private
temporary path, flushed, closed and atomically renamed before the child blocks,
so the Rust harness never observes an empty/truncated result file. The Rust
`OwnedProducer` retains the child, stdin and parsed manifest through the first
projection and the fresh-MCP replay, and asserts the real
`src/process_identity.rs::probe` is `Alive` before each `get_job`. On drop it
closes stdin, waits up to three seconds for its own child, and only then kills
that retained process. Non-projection abort/store cases may remain short-lived.

## Expected durable reservation

`reservation.json` is private mode `0600` in a private `0700` artifact
directory and carries at least:

```json
{
  "version": 1,
  "state": "reserving|reserved|staging",
  "artifact_id": "art1_<32 lowercase hex>",
  "owner": {"instance_id": "...", "session_id": "...", "project_id": "...", "job_id": "..."},
  "job_id": "<instance-id>-<32 lowercase hex>",
  "created_unix_ms": 0,
  "reserved_bytes": 0,
  "expected_bytes": 0,
  "producer_kind": "binary",
  "format": {"kind": "binary", "media_type": "application/octet-stream"}
}
```

The public store must read this reservation for usage/quota, and explicit
terminal cleanup must remove `reservation.json` as an owned file. Abort/discard
must remove the owned directory, not leave an empty tombstone.

Deferred finishes keep the reservation charged until the staged manifest is
published on successful job completion or the writer is discarded. Sixty-four
deferred one-byte writers therefore exhaust the 64-artifact staging set; 64
aborts and 64 retired tombstones must not.

## Private job marker

The compiled MCP test writes this marker only in the authoritative job journal
(`instances/<instance>/jobs/<job>.json`), not in arbitrary user return data:

```json
{
  "version": 1,
  "kind": "binary|export",
  "artifact_ids": ["art1_<32 lowercase hex>"],
  "owner": {"instance_id": "...", "session_id": "...", "project_id": "...", "job_id": "..."}
}
```

Projection requirements:

* Only a matching journal marker authorizes commit. An ordinary user value
  named `staged_artifact` or `artifact_producer` round-trips untouched.
* A completed journal can commit even if the synthetic bridge response still
  reports `running`.
* Terminal journal states (`failed`, `cancelled`, `lost`, `expired`) override a
  stale completed response, clean owned staging and persist `artifact_error`.
* Marker kinds `binary` and `export` both commit a staged manifest produced by
  the Lua producer; no magic user result key is required.
* Successful projection exposes the committed `artifact` object and must not
  leak the private marker. Its digest/byte count come from the owned
  `staged.json`/payload and committed `record.json`, never from an enriched
  fixture record.
* A digest mismatch marks the job failed with `source_changed` and removes the
  terminal staging directory so the commit cannot repeat forever.
* Core persists its own durable projection at
  `instances/<instance>/jobs/<job>.mcp-artifact.json` (version, job, instance,
  session, project, state, artifact/artifacts or artifact_error). The original
  Lua job journal bytes stay unchanged. Terminal raw journal states remain
  `failed`, `cancelled`, `lost` or `expired`; the core-owned sidecar carries
  `state:"failed"` plus the typed `artifact_error`.
* A fresh MCP process replays from the sidecar and returns the same committed
  artifact or terminal failure. Replay does not recommit, resurrect or leak the
  already-cleaned staging directory.

## Running

```sh
cargo test --locked --test artifact_lifecycle
```

The suite needs a Lua interpreter (`LUA`, `lua5.5`, `lua5.4`, `lua5.3` or
`lua`) in addition to the compiled MCP binary. If no interpreter is available,
the Lua-dependent cases print a skip; the Rust-store tombstone case still runs.
