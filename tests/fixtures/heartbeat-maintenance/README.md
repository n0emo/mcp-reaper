# Heartbeat maintenance fixture

`tests/heartbeat_maintenance.rs` uses the shipped Lua runtime store to write a
real heartbeat and then runs the compiled MCP startup maintenance path.

## Heartbeat child

`heartbeat.lua` loads `bridge/mcp_reaper_json.lua` and
`bridge/mcp_reaper_runtime_store.lua`, calls `store.heartbeat(false)`, and
exits. The Rust test starts it with `umask 022` set only in the child via
`pre_exec`; the final `instances/<instance>.json` must be `0600` from the
production writer's private publication path, with no test-side chmod.

The manifest must carry the actual child PID and the production
`process_start`/`process_start_kind` fields (`linux-proc-start` or
`posix-ps-start`). After the child exits, `src/process_identity.rs::probe` must
return `Dead`.

## Startup maintenance fixture

The same private root contains:

- one valid ready artifact created with the real `ArtifactStore::commit` API;
- one `artifact-workers-v1/<job>` directory populated with the exact production
  launcher/protocol names:

```
worker.sh
worker.log
worker.pid
worker.pid.part
worker.exit
worker.exit.part
request.json
ready.json
sealed.json
progress.json
cancel.json
finished.json
error.json
input.part
waveform.part
.waveform.part.tmp
block-000000.part
block-000000.pcm
progress.json.<32hex-session>.tmp
.worker.lock
```

The worker lock is free. A second worker directory adds `mystery.bin`.

## Assertions

Running the compiled `mcp-reaper --bridge-dir ROOT` with stdin closed performs
startup maintenance before the stdio loop and must:

- retire the ready artifact into a durable `retired` record with reason `lost`;
- remove the exact known worker directory;
- leave the unknown worker directory and `mystery.bin` pinned;
- leave the production-written heartbeat at `0600`.

No native REAPER, network, foreign process or publication is used.
