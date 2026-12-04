# mcp-reaper

A small Rust MCP server connected to REAPER through a Lua bridge.

Inspect the active project and tracks, create MIDI items, and insert MIDI notes.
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
Extract the executable and `bridge` directory together.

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

[SKILL.md](SKILL.md) describes how an agent should use the four tools, including
GUIDs, timing units, note validation, and recovery after an uncertain edit.
It is included in every binary package.

## License

[MIT](LICENSE), copyright 2026 Albert Shefner.
