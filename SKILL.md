---
name: mcp-reaper
description: Control REAPER through mcp-reaper, including explicit project selection, media and MIDI editing, FX, rendering, audio analysis, and managed Lua jobs.
---

# Working with a live REAPER project

Discover running bridges with `list_instances`, then use `list_projects` on the intended instance. Preserve
`target: {instance_id, project_id}` on subsequent calls so a changed foreground tab cannot redirect an edit.
Use the returned identities to distinguish duplicated names and unsaved projects. Multiple available instances
require explicit selection. Calls without a project target use the active tab when REAPER processes them.
For a connection or bridge error, see the [setup instructions](README.md#install).

Read [the runtime and project reference](docs/v013-tools.md) for target, handle, typed-value and job contracts.
Read [the v0.1.5 guide](docs/v015-tools.md) for inventory history, schema units, provider adapters and journaled edits.
Resource handles survive client reconnects within their owning live bridge session. They are scoped to their
instance, session and project; do not reuse a handle after its resource is deleted, project closes, or bridge restarts.
Release owned resources when finished. Do not treat a native pointer address or a list index as an identity.

## Choose the destination

Call `inspect_tracks` with `{}` to list regular tracks. Each entry has a `name`, a 1-based `index`, and a `track_guid`.
Match the requested track by name or position, then pass its GUID exactly as returned, including braces.
If two tracks match, use their indices to resolve the ambiguity. If the requested track is missing, report that.

## Tracks, mixing, routing and FX

Read [the track and FX reference](docs/track-tools.md) before constructing track-domain calls. Use `list_tracks`
and `get_track` for master and regular track identities, properties and a project revision. Track-domain edits require
`expected_revision`; refresh it after every edit or external project change. Pages can carry the same guard to prevent
mixing results from different project states. Track revisions and MIDI revisions are separate opaque tokens.

Use GUIDs to address tracks, FX and envelopes. FX addresses and route/parameter/point indexes are local to the inspected
revision. Resolve duplicate track names using the returned hierarchy and project position. Volume properties use linear
gain, pan uses native normalized values, and channel mappings use documented REAPER encodings; do not substitute dB,
percentages or MIDI channel numbers without conversion.

Discover installed effects before adding one. Main and input chains are distinct; a container's GUID selects its child
chain. Master input FX are global monitoring FX, with more limited editing guarantees. Follow returned capabilities and
the reference for supported operations. Read parameters to determine their identities and ranges before editing.

For preset or chain changes, preserve existing content unless the user requested replacement. Inspect the new FX tree,
parameters and routing after writes. Native chain and track chunks are REAPER state, not Lua or a plug-in preset file.
Prefer typed operations; use chunk replacement for deliberately broad state changes and keep a copy of the original.
Changing track chunks can also change media items and automation on that track.

Envelope points use the documented native scaling and project-time conventions. Automation items may share a pool;
editing their source can affect other instances. Inspect the pool and selected instance before changing points.

## Create an item and add notes

1. To create an empty MIDI item, call `create_midi_item` with `track_guid`, `start_seconds` and `length_seconds`.
   Position is measured from the project start. Supply a finite, nonnegative position and a finite, positive length.
   Keep the returned `item_guid`. For an edit to an existing item, use its known GUID.
2. Call `create_midi_notes` with `item_guid` and a `notes` array of 1–1024 entries. Times are in quarter notes from
   the **item start** and follow the project tempo map. For example, the following note starts one quarter note
   into the item and lasts half a quarter note.

   ```json
   {"pitch": 60, "velocity": 96, "channel": 1, "start_beat": 1, "duration_beats": 0.5}
   ```

   All five fields are required. Use integer pitches 0–127, velocities 1–127 and channels 1–16. Each start must
   be finite and nonnegative. Each duration must be finite and positive, span at least one MIDI tick after rounding,
   and fit within the item. Existing pooled or looped MIDI can share the edited source with other occurrences.
3. Check `inserted_count` against the requested batch size. Each successful edit is a separate REAPER undo entry.

## Read and edit existing MIDI

Use `list_midi_takes` to discover a `take_guid`; filters can limit discovery to a track or item. Takes can be inactive.
Use `get_midi_take` to read source bounds, playback mapping, event counts and a revision. The four original tools remain
available; `create_midi_notes` addresses an item's active take, while the editing tools address an explicit take GUID.

Call `list_midi_events` for one `kind`: `note`, `channel`, or `text_sysex`. Pages use zero-based `offset` and `limit`
(1–256). Keep the first page's revision in `expected_revision` when reading later pages.

Submit changes with `edit_midi_events`, including that revision and kind. `insert` takes complete new rows; `update`
takes complete rows including their original zero-based `index`; `delete` takes original indexes. A batch has 1–1024
operations, and each target index may appear only once. After success, read again to obtain current indexes.
Stale revisions require a fresh read and a reconsidered edit. Never substitute an old index into a new revision.

Editing positions use integer source PPQ ticks. Use `convert_midi_positions` to translate `item_qn`, `project_qn`, or
`project_seconds` into PPQ using the actual take mapping and project tempo map. Quarter notes are independent of the
time signature. Keep notes at least one tick long and events within `source_end_ppq`. Source edits affect pooled copies
and repeated loops; trimmed or looped items do not expand source events into separate occurrences.

Selection, muting, pitch, velocity, timing, transposition, quantization and humanization use complete note updates.
Channel rows cover CC, pitch bend, program changes, poly pressure and channel pressure, including supported CC shapes.
Text and SysEx payloads use hexadecimal bytes. Read [the MIDI editing reference](docs/midi-tools.md) for status values,
event shapes and payload conventions before constructing those rows.

Use `get_midi_raw` and `replace_midi_raw` for data absent from the typed interface, including note-off velocity and
opaque metadata. Preserve unfamiliar records, their ordering, and the terminal record. The payload is REAPER's packed
source data, not a `.mid` file. Raw transfers are bounded to 262,144 decoded bytes. Read the packed-format section in
[the reference](docs/midi-tools.md#packed-midi) before changing bytes.

Verify typed edits with a new event read. For opaque raw changes, compare a new raw read and use native REAPER inspection
when musical interpretation matters. Source counts alone do not prove the intended pitch, timing or event payload.

## Run Lua beyond the typed tools

Use `execute_lua` for local REAPER APIs and scripts absent from the domain tools. Read
[the Lua execution guide](docs/lua-execution.md) for arguments, return serialization, limits and native action launching.
Pass inputs through `args`, return JSON-compatible readbacks, and return GUIDs rather than userdata. Multiple Lua returns
become ordered `values`, including nil slots. Use `mcp.null` inside tables and `mcp.array()` for an explicit empty array.

Read `status` and `started` even when MCP delivered a structured result. A runtime or result-conversion error can follow
successful native changes. A transport timeout can leave the script running. Inspect the affected project, files or
external state before retrying. The response covers the synchronous chunk; deferred actions have their own lifetime.
For longer synchronous calls, `execute_lua.timeout_ms` overrides the response wait
for that request (1–60,000 ms), not the execution lifetime. Prefer a managed job
for pollable cooperative work. Stale bridge registrations are hidden by
`list_instances` unless `include_stale: true` is requested.
`instruction_limit` bounds cooperative Lua work on the current thread, and cannot interrupt a blocked native call.
Supply `undo_label` only when the script does not manage its own undo blocks. This groups applicable edits to the starting
project; it does not roll back file writes or earlier script effects after an error.

Use `execute_lua_typed` when results contain binary strings, exact 64-bit integers, non-finite numbers, shared or cyclic
tables, or native objects. Its versioned tagged value graph differs from ordinary JSON; preserve tags and references.
Read the runtime reference before passing handles or decoding typed values. The original `execute_lua` JSON contract
remains available for simple scripts.

## Discover installed APIs and run native scripts

Use `search_apis`, `search_actions` and `search_extensions` to inspect the selected installation before relying on
an extension or an unfamiliar API. Read [the discovery and native script reference](docs/v014-tools.md) for inventory
refresh, documentation provenance and generated invocation contracts. Preserve catalog revisions across pages.
`describe_api` exposes installed signature evidence and ordered argument/result descriptors. `call_api` uses the
lossless typed value format and bridge resource handles; its catalog revision differs from a project edit revision.
A callable function can still require a native script context, ownership adapter, UI state or installed provider.

Use `start_native_script` for scripts that need their own action identity, native deferred lifetime, graphics window
or extension callbacks. Each runs in a separate native Lua state. Pass serializable typed arguments and reacquire
native resources inside that script; bridge handles and live closures cannot cross Lua states. Keep the script ID
and inspect `get_native_script` after reconnecting. `stop_native_script` requests termination; wait for its terminal
state before `forget_native_script` discards its retained record. The manager cleans up the registration and wrapper
after native exit. Native callbacks and modal operations
remain subject to REAPER's own scheduling and termination limits. Read the reference before managing their lifetime.

## Projects, media, playback and audio

Use the project tools for notes, settings, tempo/meter maps, markers, regions, selections and ext-state. Read a current
project revision before editing. Saving a project writes files and project lifecycle operations change open tabs;
check returned identities rather than assuming the previously active tab is still the target.

Read [the media and workflow reference](docs/workflow-tools.md) before item/source, take FX, render, analysis or UI calls.
Use GUIDs for items and takes; inspect source offset, playrate and looping before trimming or replacing media. Take FX
belong to an explicit take, independently of track main/input chains. Inspect parameter ranges and named identities.
Transport and UI operations have observable effects outside undoable project edits; verify returned state.

Rendering and audio analysis return managed jobs. A render artifact and a waveform/statistics result are different
outputs: numerical analysis does not mean the language model has heard the audio. Check whether analysis uses a take
source or track audio and whether FX are included before interpreting its values.

## Manage background work

Retain the `job_id` returned by a start tool and poll `get_job`; inspect status, progress, logs, result and errors.
Reconnect to the owning instance and query that same job after a client disconnect. Do not submit a duplicate start
solely because the client disconnected or a response timed out. Use `list_jobs` to recover known live or journaled work.

Jobs execute cooperatively on the REAPER thread. Yield regularly from custom Lua jobs and register cleanup for owned
resources. Some native APIs require the main ReaScript Lua thread in addition to REAPER's UI thread; call those through
`mcp.main(fn, ...)` from a job. Audio-accessor reads use this route. Cancellation is a request until the job reports a
terminal outcome; it cannot interrupt a blocked native
call or modal UI. Lost jobs after bridge/host restart cannot resume arbitrary Lua stacks. Inspect partial side effects
before restarting them. Forget completed job records only after their result is no longer needed.

## Recover from an uncertain edit

For new edits that need a recoverable identity, use `apply_edit_request` with a unique caller-generated `request_id`
and the originating `target.instance_id`. Keep the complete payload and project target. Retry with that same payload
or query `get_edit_request`; a conflicting payload is rejected and an `unknown` outcome is never replayed automatically.
After a full host restart, use a live bridge sharing the spool and the old `origin_instance_id` to read the receipt.
Supported project edits can share one undo group. Check each step, `rollback` and `external_effects`; files, UI,
transport, plug-ins and background work have separate effects. [Exact edit contracts](docs/v015-execution.md)

If a write times out, the edit may already exist. Check the item or REAPER's Undo History before retrying to avoid
creating a duplicate. Use the new take and event inspection tools to check the actual state. The original insertion
tool's count confirms how many notes were accepted; read the notes to verify their fields.
