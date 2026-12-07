# Projects, timeline, Lua values and jobs

## Address a running project

Call `list_instances` and choose an available `instance_id`. Pass it to `list_projects`, then use the returned `project_id` for operations on that tab. A project ID belongs to one open tab in one bridge session. Two tabs loaded from the same file have separate IDs, and saving an unsaved tab keeps its ID. Reopening it creates a fresh ID. The project path and zero-based tab index are descriptive fields. The following example shows the arguments to `get_project_details`.

Stale instance registrations are hidden by default. Use `list_instances` with
`{"include_stale": true}` for diagnosis; discovery does not delete their jobs,
artifacts or spool directories. [Discovery and transport waits](transport-and-instances.md)

```json
{
  "target": {
    "instance_id": "replace-with-instance-id",
    "project_id": "replace-with-project-id"
  },
  "time_seconds": 4
}
```

With the default target, a single live instance uses its active tab. When several instances are available, supply `target.instance_id` or configure the server with `--instance`. `select_project` changes the visible tab persistently. For a call addressed to a background tab, the bridge can briefly select it to support APIs that act on the active project, then restore the previous tab. A script or project lifecycle tool can itself switch or close tabs. An edit that accepts `expected_revision` checks the opaque token against the target tab immediately before acting. Read a fresh token from that same project after editing. [Runtime schemas](../schemas/runtime-tools.json)

## Edit a project or timeline

| Tools | Inputs and observable result |
| --- | --- |
| `get_project_details`, `set_project_notes` | Read project name, notes, length, track/item counts and the tempo, meter and absolute quarter-note position at a time in seconds. Write UTF-8 project notes. |
| `create_project`, `open_project` | Create an empty tab or open an absolute local `.rpp` path in a new tab. Both return the new tab identity, path and revision. |
| `save_project`, `close_project` | Save in place or give an absolute `.rpp` destination. When changing to an existing destination, `overwrite: true` explicitly permits replacement. Close a saved, clean tab. Save untitled projects to an explicit path first, including newly created empty tabs. |
| `get_project_properties`, `set_project_properties` | Read or edit the current tempo in BPM, master play rate, project sample rate in Hz, sample-rate override, title and author. The read includes the timeline display offset in seconds. |
| `convert_project_time` | Convert between project seconds and absolute quarter notes using the tab's tempo map. Negative positions describe preroll. |
| `get_timeline_ranges`, `set_timeline_range` | Read both time-selection and loop boundaries. Set either range in project seconds. Supply two zeros to clear it. REAPER's linked-range preference can move the other range. The result includes both. |
| `list_project_markers`, `create_project_marker`, `set_project_marker`, `delete_project_marker` | Read, create, update and remove markers or regions. Use `marker_guid` for edits. Creating a region requires a positive duration. The optional native color is zero for default or `ColorToNative(r,g,b) \| 0x1000000`. |
| `list_tempo_markers`, `set_tempo_marker`, `delete_tempo_marker` | Read ordered tempo and meter markers. Omit the zero-based index to insert. Supply it with the original revision to replace or delete. For an explicit meter, send both numerator and denominator. `linear` controls the transition. REAPER can align a time-signature change to a measure boundary, so read back its actual position. |
| `get_project_ext_state`, `set_project_ext_state` | Read or replace one section/key pair. An empty value deletes the key. A missing key returns `exists: false`. Save the project to persist changes across reload. |

Each timeline or lifecycle mutation requires `expected_revision`. Marker and tempo lists accept zero-based `offset` and `limit` (1–256, default 128). Each page reports the unfiltered total. Advance by the number returned, since the bridge also bounds response bytes. Note, metadata, marker and ext-state values are limited to 65,536 UTF-8 bytes. Native Undo covers project-content operations such as marker edits. UI selection, project file writes, ext-state and tab lifecycle have their own native behavior. [Project and timeline schemas](../schemas/v013-tools.json) · [REAPER project marker API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetRegionOrMarker) · [REAPER tempo API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#SetTempoTimeSigMarker)

## Pass Lua values across calls

Use `execute_lua_typed` for Lua values that require an exact representation. Pass `args` as an ordered array of tagged values. Lua receives both varargs (`...`) and a packed `args` table with an explicit `args.n` length. The result contains `wire_version: 1` and an ordered `values` array. Read `status`, `started`, `error` and the captured log to distinguish compilation, execution and return-encoding outcomes. Lua runs with the local REAPER process's privileges. The original `execute_lua` continues to accept ordinary JSON. [Existing Lua execution contract](lua-execution.md)

| Tag | Payload | Example or meaning |
| --- | --- | --- |
| `nil` | No payload | `{"type":"nil"}` preserves an empty return slot. |
| `boolean` | `value`, JSON boolean | `{"type":"boolean","value":false}` |
| `integer` | `value`, signed decimal string | `{"type":"integer","value":"9223372036854775807"}` retains all 64 bits. |
| `float` | `value`, 16 hex digits | `3ff0000000000000` is 1.0, `8000000000000000` is negative zero. Bytes are IEEE 754 binary64, most significant first. Infinity and NaN use their actual bit patterns. |
| `string`, `bytes` | `value`, UTF-8 text or pairs of hex digits | A Lua string containing NUL or invalid UTF-8 returns as bytes. Both tags decode into Lua strings. |
| `table` | String `id` and an array of `{key,value}` entries | Keys and values use the same tags. Integer keys preserve arrays, holes and maps with mixed key types. Entry order follows Lua table iteration. |
| `ref` | String `id` | Names a table in this tuple, including a forward reference, shared child or cycle. Each table definition has a unique ID within the tuple. |
| `handle` | `value` containing `session_id`, `project_id`, `id`, `kind` | Returns a retained native or Lua object to its originating bridge session and project. Functions, threads and tables with metatables can use handles. |

For a binary round trip, call `execute_lua_typed` with these arguments. The return has four slots, including the final nil.

```json
{
  "source": "local payload = ...; return payload, nil, math.maxinteger, nil",
  "args": [{"type":"bytes","value":"00ff41"}]
}
```

Use `resolve_resource` with a track, item or take GUID. For track FX or take FX, include the owning track or take GUID as `owner_guid`. An FX handle resolves inside typed Lua to a table with `owner`, current `address`, `kind` and `guid`. Use the owner and address with the corresponding TrackFX or TakeFX API. Native object handles are borrowed. `release_resource` drops the binding, and a handle created through `mcp.own(value, destructor, validator)` also runs its registered destructor. Use `list_resources` to enumerate retained handles for the target project. The explicit validator is optional and should check provider-owned objects whose native type the bridge cannot identify. After deletion, tab closure or bridge restart, obtain a fresh handle from current project state. The bridge checks observed project lifetimes, native pointers and GUIDs where available. A native script can delete and restore an object between observations. If REAPER reuses all identity evidence during that interval, the bridge cannot distinguish that recreation. [REAPER pointer validation](https://www.reaper.fm/sdk/reascript/reascripthelp.html#ValidatePtr2)

## Run work across REAPER defer cycles

For an opaque borrowed object, `mcp.borrow(value, validator)` retains a validation rule without acquiring ownership.
Provider-specific validators receive `(value, project_pointer)` and return true while the object is valid.
Use `mcp.own` when the bridge must also run a destructor. Native project-owned tracks, items, takes and envelopes
already have host pointer/GUID checks and remain borrowed.

`start_lua_job` returns a job record. Poll `get_job` with its `job_id`. REAPER resumes the job’s Lua coroutine on its UI thread with the originating project selected. Divide work into small slices and publish progress from zero to one with `mcp.yield(fraction, message)` or `mcp.sleep(seconds, fraction, message)`.

A native API that requires the main ReaScript Lua thread can run through `mcp.main(fn, ...)`. The job yields, the bridge invokes the callback on that thread in the selected project, and the next job resume receives its ordered results. Keep that callback bounded and register cleanup inside it when acquiring an owned native object. The audio analysis tool uses this mechanism for native audio-accessor reads.

Use `mcp.progress(fraction, message)` to update progress without yielding. The new value is published at the next yield or completion. Use `print` or `mcp.log` for bounded logs. Register release callbacks immediately after acquisition with `mcp.finally(fn)` or `mcp.own`. Job finalizers execute in reverse registration order on completion, failure, cancellation and deadline expiry. A cleanup exception appears separately in `cleanup_error`. A job-owned capability expires with its job. A script that needs to return a result from it should read the value before completion. At each resume the runtime revalidates input handles. Scripts that acquire or hold additional raw pointers between yields must validate them before use. [Lua coroutines](https://www.lua.org/manual/5.4/manual.html#2.6)

```lua
local total = ...
for i = 1, total do
    -- Perform one bounded unit of work here.
    mcp.yield(i / total, "Finished " .. i .. " of " .. total)
end
return total
```

Successful jobs reach `completed` and carry versioned tagged results. Other terminal outcomes include `failed`, `cancelled`, `expired` and `lost`. `cancel_job` requests cancellation, and a later `get_job` observes the terminal state after cleanup. Optional `deadline_seconds` and the instruction budget are cooperative. A blocking native call or modal dialog must return before the bridge can act.

An MCP disconnect leaves the job running. The private spool retains records for reconnect. `list_jobs` returns discovery summaries with up to 1,024 bytes of the log. `get_job` returns the full bounded log and any terminal result. After a host restart a session-bound handle in a saved result is expired. A confirmed terminated session can report `lost`. An overdue heartbeat with uncertain host status can report `unreachable`. A process crash can prevent finalizers from running. `forget_job` deletes a terminal record. [Runtime tool schemas](../schemas/runtime-tools.json)

## Runtime bounds

| Resource | Bound |
| --- | --- |
| Lua source and optional diagnostic name | 256 KiB UTF-8 source, 256 bytes for the name |
| Tagged arguments or return tuple | 128 slots, 4,096 graph nodes, 20 nesting levels and a 128 KiB string payload budget |
| Retained Lua and native resources | 512 per bridge session |
| Managed jobs | 16 active jobs per instance, 64 retained records per originating instance. Admitting another job can remove an older terminal record. |
| Per-job log and diagnostics | 16 KiB log, 4 KiB error text, 1,024-byte progress message |
| Cooperative execution | A managed job defaults to 1,000,000 Lua VM instructions per resume. An explicit limit is 1,000–50,000,000. The optional wall-time deadline is at most 86,400 seconds. |

A typed Lua invocation invalidates existing revision tokens when it enters the chunk. A general Lua job invalidates tokens on each resume, even if its script only reads data. The dedicated pre-FX audio analysis job checks its original revision between blocks without invalidating it. Project changes during analysis can end that job with an error. Reacquire revision tokens before editing while other work is running.

## Coverage

The typed tools cover the project and timeline operations above. The native integration suite exercises them through the stdio server on disposable projects, verifies selected changes with direct ReaScript reads and checks on-disk project persistence. Other workflows have a separate tool reference. Platform and API qualification is tracked per capability. [Timeline tests](../scripts/test-timeline.py) · [Workflow tools](workflow-tools.md) · [Coverage roadmap](../TODO.md)
