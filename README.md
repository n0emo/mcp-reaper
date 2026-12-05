# mcp-reaper

A Rust MCP server connected to REAPER through a Lua bridge.

Select REAPER instances and project tabs explicitly. Edit projects, timeline, tracks, media items,
audio takes, FX and MIDI. Discover installed APIs, actions and extensions. Run trusted Lua
synchronously, as managed background jobs, or as independent native ReaScript actions.
Render audio, analyze samples, and control transport and native UI workflows.
Python, native REAPER extensions, and Lua socket modules are not required.

```text
MCP client  <-- stdio -->  Rust executable
                                |
                         local request files
                                |
                         Lua inside REAPER
```

## Install

Use REAPER 7.86 or newer for the v0.1.5 tool surface. The native suites qualify REAPER 7.86;
older installations may lack APIs used by the new tools.

Download the package for your operating system and CPU from
[GitHub Releases](https://github.com/n0emo/mcp-reaper/releases).
Development packages are also available as GitHub Actions artifacts.
Extract the executable and the complete `bridge` directory together. The Lua
modules in that directory are required alongside the main script.

1. Open REAPER's **Actions → Show action list**.
2. Choose **New action → Load ReaScript** and select
   `bridge/mcp_reaper_bridge.lua`.
3. Run the script. Run it again after restarting REAPER.
4. Configure your MCP client to launch the executable over stdio.

Generic client configuration:

```json
{
  "mcpServers": {
    "reaper": {
      "command": "/absolute/path/to/mcp-reaper"
    }
  }
}
```

On Windows, use an absolute path to `mcp-reaper.exe` and escape backslashes in
JSON. Your client's configuration format may differ.

## Tools

| Tool | Purpose |
| --- | --- |
| `get_project_name` | Read the active project's name. |
| `inspect_tracks` | List regular tracks with names, GUIDs, and 1-based positions. |
| `create_midi_item` | Create an empty MIDI item on a track identified by GUID. |
| `create_midi_notes` | Insert a validated batch of notes in an item's active MIDI take. |
| `list_midi_takes` | Discover active and inactive MIDI takes, optionally filtered by track or item. |
| `get_midi_take` | Read a take's placement, source bounds, event counts, and revision. |
| `convert_midi_positions` | Convert between source ticks, project seconds, and quarter-note positions. |
| `list_midi_events` | Read notes, channel events, or text/SysEx in bounded pages. |
| `edit_midi_events` | Insert, update, and delete an event family in one validated batch. |
| `get_midi_raw` | Read the native packed MIDI source as hexadecimal bytes. |
| `replace_midi_raw` | Replace a packed source after validating its revision, framing, and bounds. |

The seven MIDI editing schemas are defined in
[schemas/midi-tools.json](schemas/midi-tools.json). See
[the MIDI editing reference](docs/midi-tools.md) for all fields and limits.

Track management, mixing, routing, grouping, FX chains, plug-in parameters and automation
are described in [the track and FX reference](docs/track-tools.md), with canonical contracts
in [schemas/track-tools.json](schemas/track-tools.json). These tools address master and regular
tracks by GUID and guard edits with project revisions. Existing MIDI tools remain compatible.

### Run Lua directly

`execute_lua` runs a source string inside REAPER, with JSON arguments and ordered
return values. It can use the full local ReaScript API, installed modules, files,
and operating-system facilities. Use the typed tools for common edits and Lua for
operations they do not expose.

```json
{
  "source": "local t = reaper.GetTrack(0, 0)\nreturn t and reaper.GetTrackGUID(t), reaper.CountTracks(0)",
  "source_name": "inspect-first-track"
}
```

Inspect `status`, `started`, `values` and `log` in the response. A script error can
leave earlier changes or deferred work in place. Optional undo grouping and an
instruction budget have the limits described in [the Lua execution guide](docs/lua-execution.md).
The bridge directory must stay private and user-owned, including while no MCP
client is running; on Windows, restrict its ACL to the intended user.

### Select an instance and project

Call `list_instances`, then `list_projects` with the intended instance. Supply their returned IDs on later calls:

```json
{
  "target": {
    "instance_id": "INSTANCE-ID-FROM-LIST-INSTANCES",
    "project_id": "PROJECT-ID-FROM-LIST-PROJECTS"
  }
}
```

`target` is optional on all tool inputs. With one available bridge, the server selects that instance automatically.
With several, supply `target.instance_id` or launch the server with `--instance ID`.
An explicit project target is resolved in that instance; a foreground tab change cannot redirect it.
Without a project target, calls use the active project when they execute.

Resource handles remain inside their owning bridge session and project. They survive MCP client reconnects and
reject invalid or deleted objects. `execute_lua_typed` provides a versioned tagged value format for binary strings,
exact Lua integers, floating-point bit patterns, nil return slots, shared/cyclic tables, and opaque handles.
The original `execute_lua` JSON format remains compatible.

See [the runtime and project reference](docs/v013-tools.md) and
[runtime schemas](schemas/runtime-tools.json) for ownership, limits and recovery behavior.

### Background jobs and media workflows

`start_lua_job` runs cooperative Lua work with progress, bounded logs, cancellation and finalizers.
Keep its job ID and query `get_job` after reconnecting; a disconnected MCP client does not cancel the job.
Job journals distinguish completed work, a lost session and an unresponsive host. Arbitrary Lua stacks cannot
resume after a host restart, and cancellation cannot interrupt a blocked native call.

Dedicated project tools cover settings, saved and unsaved tabs, notes, tempo/meter maps, markers, regions,
time/loop selections, timeline conversions and project ext-state. See
[the project schemas](schemas/v013-tools.json).

Dedicated media tools cover item creation/import, placement and splitting, take sources and stretch markers,
take FX, transport, render settings, rendering, sample analysis and native UI actions.
Read [the workflow reference](docs/workflow-tools.md) and
[workflow schemas](schemas/workflow-tools.json) for supported operations and platform boundaries.
Render and analysis jobs expose observable results; numerical audio analysis alone does not give a text-only
client audio perception.

### Installed APIs and native scripts

`search_apis`, `search_actions` and `search_extensions` inspect the selected installation.
`refresh_api_inventory` rebuilds the catalog and reports changes. Keep the returned catalog revision
when paging or invoking a previously inspected API. `describe_api` provides signature evidence and generated
argument/result descriptors; `call_api` takes ordered arguments and returns lossless typed values.

`start_native_script` launches a registered Main-section ReaScript with its own action identity and Lua state.
It supports native `defer`, `atexit`, `gfx` and extension callbacks. Retain the script ID, query
`get_native_script` or `list_native_scripts` after reconnecting, request shutdown with `stop_native_script`,
and discard a terminal script's retained journal with `forget_native_script`.
The manager removes its action registration and wrapper after native exit.
Native scripts use their own state, so bridge resource handles cannot cross into their arguments.

Read [the discovery and native script reference](docs/v014-tools.md) for local help discovery,
provider detection, callback contexts, cancellation and recovery boundaries.

Version 0.1.5 retains inventory snapshots across bridge sessions, compares signatures and deprecation evidence,
and accepts declarative module manifests with object, operation and context filters. Schemas expose quantity units
and representative underlying ReaScript APIs. Journaled edit requests recover outcomes after client timeouts;
supported project edits can share one undo group. Context-aware actions and explicit extension adapters report
their installed-provider requirements. Read [the v0.1.5 guide](docs/v015-tools.md) for contracts and examples.

### Project name

Call `get_project_name` with an empty arguments object:

```json
{}
```

The structured result looks like this:

```json
{
  "name": "My Song.rpp"
}
```

The name comes directly from REAPER, including its extension when present.
An unsaved project uses whatever name REAPER returns; the bridge does not invent
a filename. The request reads the active tab when REAPER processes it.

### Tracks and MIDI

Call `inspect_tracks` with `{}` and use a returned `track_guid` to create an item:

```json
{
  "track_guid": "{GUID-FROM-INSPECT-TRACKS}",
  "start_seconds": 4.0,
  "length_seconds": 8.0
}
```

Pass the returned `item_guid` to `create_midi_notes`:

```json
{
  "item_guid": "{GUID-FROM-CREATE-MIDI-ITEM}",
  "notes": [
    {
      "pitch": 60,
      "velocity": 100,
      "channel": 1,
      "start_beat": 0.0,
      "duration_beats": 1.0
    }
  ]
}
```

Pitches range from 0 to 127, velocities from 1 to 127, and channels from 1 to 16.
Note timing uses quarter-note beats relative to the item's start and follows the
project tempo map. Notes must fit inside the item and last at least one MIDI
tick. A batch contains at most 1024 notes.

Each edit creates an undo entry. If an edit times out, inspect REAPER and its undo
history before retrying: a missing reply does not prove that the edit failed.
For existing pooled or looped MIDI items, REAPER's normal source-sharing behavior
applies. New items are the simplest starting point.

### Edit existing MIDI

1. Call `list_midi_takes` to discover the target `take_guid`.
2. Call `list_midi_events` with that GUID and `kind: "note"`. Retain the returned
   `revision` and event indexes.
3. Copy a complete event row, change the desired fields, and pass it in the
   `update` array of `edit_midi_events`, with the same `take_guid`, `kind`, and
   `expected_revision`.

The editing interface uses integer source PPQ ticks. Use
`convert_midi_positions` to translate musical or timeline positions. MIDI
channels remain 1–16. Selection, muting, transposition, quantization, and
humanization can be expressed by updating the corresponding event fields.

Indexes belong to the revision that produced them. After a successful edit,
read again before applying another indexed edit. A stale revision is rejected.
Each batch is validated before mutation, groups its changes into one undo
entry, and restores the MIDI snapshot if REAPER reports an editing failure.

Source edits affect pooled copies and loop repetitions. Typed edits keep the
source length fixed. Raw replacement preserves the terminal record and source
end, and is limited to 262,144 decoded bytes per call.

### Update from v0.1.0

Replace the executable and the complete bridge directory. Stop the old bridge
in REAPER's Actions window, then run the updated script once. If you configured
a startup loader, update the bridge files at the path that loader uses.

## Bridge settings

Both processes use the same local directory by default:

| System | Directory |
| --- | --- |
| Linux and macOS | `$HOME/.mcp-reaper/bridge` |
| Windows | `%USERPROFILE%\.mcp-reaper\bridge` |

For a custom location, set `MCP_REAPER_BRIDGE_DIR` in the environment of **both**
REAPER and the MCP server. The executable also accepts `--bridge-dir PATH`.
On Unix, an existing bridge directory must belong to your user and have no group
or other permissions (`chmod 700 /path/to/bridge`).

```bash
mcp-reaper --bridge-dir /path/to/bridge --timeout-ms 3000
```

REAPER must be running with the bridge script active. A missing response becomes
a tool error after three seconds by default. To stop the bridge, terminate its
running ReaScript through REAPER's Actions interface.

Version 0.1.3 registers each bridge in `instances/INSTANCE-ID.json` and uses a separate
`instances/INSTANCE-ID/` request directory underneath the configured root. Keep the entire root private.
Install the complete new bridge directory when upgrading; older bridge scripts cannot process the new tools.

## Development

For future contributions, the [implementation handoff](docs/plans/implementation-handoff.md) maps the remaining roadmap to proposed contracts and acceptance tests. Released tool schemas live directly under `schemas/`.

Install stable Rust and [just](https://github.com/casey/just), then run:

```bash
just
just check
just test
just build
```

Install the executable into Cargo's binary directory with:

```bash
cargo install --path .
```

Optional tests against a real, isolated REAPER instance require Python 3.10+
and REAPER on `PATH`:

```bash
just test-reaper
just test-midi
just test-tracks
just test-runtime
just test-timeline
just test-workflows
just test-native
just test-v015
```

The `justfile` lists common tasks and separates related recipes with blank lines.
See [build instructions](docs/build.md) for cross-compilation, c3c SDK setup, and
package commands.

GitHub Actions builds packages for:

- Linux x86_64 and aarch64.
- Windows x86_64 and aarch64.
- macOS aarch64.

Windows and macOS are cross-compiled using SDKs provisioned by c3c. Rust compiles
the executable; c3c supplies the target system libraries. SDKs are build inputs
and are not included in application packages.

Release publication also requires isolated real-REAPER 7.86 integration suites on Linux x86_64 and aarch64.
Native macOS ARM64 REAPER 7.86 checks cover the recorded inventory, timeline, editing, action and provider scenarios;
see [qualification evidence](TODO.md). Windows packages have cross-build checks and a reported manual smoke test.
Full platform qualification, plug-in UI coverage and hardware workflows remain profile-specific.

The current server implements a deliberately small MCP stdio surface with
`serde_json`. Future features and protocol work are tracked in [TODO.md](TODO.md).

## Agent guidance

[SKILL.md](SKILL.md) describes how an agent should use the tools, including
GUIDs, timing units, note validation, and recovery after an uncertain edit.
It is included in every binary package.

## License

[MIT](LICENSE), copyright 2026 Albert Shefner.
