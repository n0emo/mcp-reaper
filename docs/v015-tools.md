# Inventory evidence, units and recoverable edits

Version 0.1.5 adds durable API inventory evidence, module manifests, explicit quantity units,
context-aware actions, provider adapters and journaled edit requests. Existing domain tool inputs remain compatible.
Generated accessor and SWS calls now enforce managed ownership and bounded buffers; reacquire those resources
through their supported constructors rather than passing arbitrary borrowed pointers.
The canonical contracts are in the [discovery schemas](../schemas/discovery-tools.json),
[release schemas](../schemas/v015-tools.json) and the existing domain schema files.

## Inspect what the installation provides

Use `refresh_api_inventory` to capture a new inventory, then retain its catalog revision.
`list_api_inventory_history` lists the retained snapshots and their local artifact paths.
`compare_api_inventories` compares two retained revisions, including changed signatures and deprecation
metadata. `get_api_qualification_profile` identifies the REAPER build, platform, architecture, Lua and bridge
versions, providers and manifest evidence for the current inventory.

An available function, an installed file, a declared module and a passing provider-version probe are different
evidence. A profile reports those distinctions; it does not claim every installed function has passed a test.
Snapshots persist in the private bridge root and can be compared across bridge sessions and host builds.
The Rust server compares immutable snapshots outside REAPER's UI thread. Comparison retains normal live-instance
selection checks; pin an available instance when several bridges share the spool.
See [discovery and history](v015-discovery.md) for manifest examples, filtering, persistence and artifact bounds.

## Read quantity units from schemas

Numeric schema fields use `x-unit` metadata. Names and descriptions explain the coordinate origin,
index base or native encoding when a unit alone is insufficient. This metadata covers statically typed domain
quantities; arbitrary Lua values and plug-in or generated API values still need their provider's unit contract.
For example:

| Quantity | Convention |
| --- | --- |
| Project positions and durations | Positions use seconds from project zero unless stated otherwise; durations use elapsed seconds. |
| Musical time | Quarter notes through the project's tempo map; four quarter notes need not equal one measure. |
| MIDI source positions | Discrete events use integer take-source PPQ ticks; conversions can return fractional ticks. Use `convert_midi_positions` for take offset/playrate mapping. |
| Samples | Frame positions or counts at the reported sample rate; positions can be fractional during conversion. |
| MIDI channels | One-based channels 1–16 in domain MIDI tools; native ReaScript calls may use zero-based channels. |
| Mixing volume | Linear gain; 1 is unity and 0.5 is approximately −6.02 dB. |
| Pan, width and parameter values | Native or normalized values as specified by the individual field. |
| Array and event indexes | Zero-based unless the field explicitly documents a one-based index. |

`convert_project_time` converts seconds, quarter notes and samples. It returns the effective project sample
rate with sample coordinates when REAPER exposes one. MIDI conversions use the source take's mapping,
including its offset and playback rate. Do not substitute a fixed BPM, global sample rate or display offset.

Each task-oriented input schema also exposes `x-reaper-apis`, a list of representative native calls used by
that operation. The list explains the route; it is not an exhaustive trace of helper calls or plug-in internals.

## Compose a domain edit through Lua

For a track addressed by GUID, the domain route for setting linear gain to 0.5 is:

```json
{
  "track_guid": "{TRACK-GUID}",
  "properties": {"volume": 0.5},
  "expected_revision": "REVISION-FROM-LIST-TRACKS",
  "target": {"instance_id": "INSTANCE", "project_id": "PROJECT"}
}
```

Pass that object to `set_track`. It checks the revision, resolves the track in the target project, creates
an undo entry, and returns the retained properties. The equivalent trusted `execute_lua` operation is:

```lua
local project = reaper.EnumProjects(-1)
local track
for i = 0, reaper.CountTracks(project) - 1 do
    local candidate = reaper.GetTrack(project, i)
    if reaper.GetTrackGUID(candidate) == args.track_guid then track = candidate; break end
end
assert(track, "Track was not found")
assert(reaper.SetMediaTrackInfo_Value(track, "D_VOL", args.gain))
return reaper.GetTrackGUID(track), reaper.GetMediaTrackInfo_Value(track, "D_VOL")
```

Supply JSON `args` containing `track_guid` and `gain: 0.5`, the same explicit `target`, a fresh
`expected_revision`, and `undo_label: "Set track gain"`. Read `status`, `started` and the returned values.
The Lua route has broader authority and fewer domain checks. See [Lua execution](lua-execution.md).
For a generated invocation, resolve the track GUID with `resolve_resource` using `kind: "track"`, then describe
and invoke `SetMediaTrackInfo_Value` with that scoped handle and ordered tagged arguments. Inspect `D_VOL`
independently afterward.

## Retry and group edits

Use `apply_edit_request` with a caller-chosen `request_id` when an edit must remain identifiable after a
transport timeout. The originating instance ID is required; keep its complete payload and explicit instance/project target. A matching retry returns
the recorded outcome; a changed payload with the same ID is rejected. Query `get_edit_request` to recover
its result. After a full host restart, query the old receipt through a live bridge sharing the spool by supplying
`origin_instance_id`. An interrupted request with no confirmed outcome becomes `unknown` and is not executed again.

For a supported group, supply `undo_label` and up to 32 steps. Each step names an existing mutating tool
and supplies its arguments. Steps inherit the outer target; nested request wrappers and routing overrides
are rejected before dispatch. A current project revision can be supplied once on the outer request.
Project-domain step revisions can be filled by the bridge; MIDI event edits still require their own take
revision, and generated API calls use catalog revisions. These tokens are not interchangeable.

Groups accept the documented reversible project-edit subset. A failed group attempts to restore that group's
undo state and reports whether restoration succeeded. File writes, transport, UI, background work and arbitrary
Lua/native APIs have separate effects; such operations use the single-step journaled route and report their
possible external effects. Read the request state, each step's outcome, `rollback` and `external_effects`.
See [edit requests, action contexts and adapters](v015-execution.md) for exact bounds and provider contracts.

## Release evidence

Native CI captures Linux x86_64 and ARM64 inventories and test logs. Releases include
`mcp-reaper-native-evidence.tar.gz` and its checksum alongside the five platform packages.
Set `MCP_REAPER_EVIDENCE_DIR` to retain native tool-call records and `MCP_REAPER_ARTIFACT_DIR` to retain discovery
artifacts during local suites. Test fixtures and declared example modules are identified as such in the evidence;
they do not establish that a third-party provider is installed or qualified.
