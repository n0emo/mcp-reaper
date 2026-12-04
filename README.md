# mcp-reaper

A small Rust MCP server connected to REAPER through a Lua bridge.

Inspect and manage tracks, routing, FX chains and automation, or run Lua directly.
Create MIDI items,
and read or edit notes, channel events, text, SysEx, and packed source data.
Python, native REAPER extensions, and Lua socket modules are not required.

```text
MCP client  <-- stdio -->  Rust executable
                                |
                         local request files
                                |
                         Lua inside REAPER
```

## Install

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

## Development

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

The current server implements a deliberately small MCP stdio surface with
`serde_json`. Future features and protocol work are tracked in [TODO.md](TODO.md).

## Agent guidance

[SKILL.md](SKILL.md) describes how an agent should use the tools, including
GUIDs, timing units, note validation, and recovery after an uncertain edit.
It is included in every binary package.

## License

[MIT](LICENSE), copyright 2026 Albert Shefner.
