# Track editing in v0.1.2

Start with `list_tracks` and pass the returned `track_guid` and `revision` to an edit. For an empty project, `list_tracks` still returns the revision needed by `create_track`. Use `include_master: true` to discover the master track. Its index is −1. Regular track indexes start at zero. The original `inspect_tracks` keeps its own one-based indexes. [Machine-readable tool contracts](../schemas/track-tools.json)

Every track tool returns a project revision. Reads accept an optional `expected_revision` and writes require it. A revision belongs to the active project and bridge session. Use the revision returned by the last successful call. A change elsewhere in the project may invalidate it. If REAPER rejects a stale revision, read the current state before rebuilding the edit. After a timeout, inspect the target before retrying a write. Edits that change project state use one undo block. An operation that already has the requested state can return immediately. REAPER or a plug-in can quantize or normalize values. Use the returned readback or a fresh read for the stored result.

Track, FX and envelope GUIDs survive ordinary reordering. Resolve an FX or envelope under its owning track. Routes, automation items, parameters and envelope points use zero-based indexes within their owner. Protect those indexes with the revision from the discovery call. List tools that accept `offset` and `limit` default to offset 0 and limit 128, and return at most 256 rows with the total number of matches. REAPER processes requests on its main thread.

## Track layout and mixing

| Tools | Scope |
| --- | --- |
| `list_tracks`, `get_track` | Read names, GUIDs, project order, selection, folder depth and depth change. Get a single track for mixer, recording, panel and playback-offset settings. |
| `create_track`, `set_track`, `move_track`, `delete_track` | Insert at an index, change a sparse set of properties, move a regular track to a final index or remove a regular track and its contents. |
| `set_track_folder_structure` | Set several folder deltas together. +1 opens a folder, zero continues at the same depth and negative values close one or more levels. The resulting track order must describe a balanced tree. |
| `get_track_property`, `set_track_property` | Read or set supported native scalar and string fields. Specify `kind` as `number` or `string` and provide REAPER’s exact property key. These cover additional track settings such as fixed lanes, MIDI channel mapping, layouts, razor edits and persistent extension values. |
| `list_track_groups`, `set_track_group` | Read group roles and replace both 32-bit masks for a role. Bit zero of `low` selects group 1 and bit zero of `high` selects group 33. Native names include `VOLUME_LEAD`, `VOLUME_FOLLOW` and `MEDIA_EDIT_LEAD`. |
| `list_track_routes`, `create_track_route`, `set_track_route`, `delete_track_route` | Address a `send`, `receive` or `hardware` route by owner, category and index. Create a receive by creating a send on the source track. |
| `get_track_state_chunk`, `set_track_state_chunk` | Read or replace native serialized track state, including the track’s contained items, envelopes and FX. Transfer up to 262,144 decoded bytes as pairs of hex digits. Start with the target’s own current chunk and retain its identity. |

Moving a folder track moves its entire subtree. Its final index must leave room for all descendants. Deleting a folder track removes that track and promotes its surviving children by one level.

Track state replacement preserves the track GUID and folder delta. It accepts fresh item/take identities and deletions,
but rejects item/take GUID collisions with other tracks, and duplicate FX or envelope GUIDs inside the replaced track.
Opaque plug-in/source payloads and shared MIDI pool identifiers are kept separate from object identity validation.

A track volume of `1.0` is unity gain, `0.5` is about −6.02 dB and `0` is silence. Pan and width range from −1 to +1. `channels` is an even count from 2 to 128. `color` uses REAPER’s platform-native packed color and custom-color flag. `record_input` uses the native audio/MIDI bit field. The unit of `play_offset` is seconds unless bit 1 of `play_offset_flags` selects samples. Some properties apply only to regular tracks, a particular pan mode or the current lane configuration. [Track numeric attributes](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetMediaTrackInfo_Value) · [Track text attributes](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetSetMediaTrackInfo_String)

For example, to send a stereo pair to channels 3 and 4 of a bus, first set the destination track’s `channels` to at least 4. Use the revision returned by that edit when creating the send. Replace the GUIDs and revision below with values from the project.

```json
{
  "track_guid": "{11111111-1111-1111-1111-111111111111}",
  "destination_track_guid": "{22222222-2222-2222-2222-222222222222}",
  "expected_revision": "revision-from-the-last-edit",
  "category": "send",
  "properties": {
    "source_channels": 0,
    "destination_channels": 2,
    "midi_flags": 31,
    "volume": 1.0
  }
}
```

Here `source_channels: 0` selects the first stereo pair, `destination_channels: 2` selects the destination offset, and `midi_flags: 31` disables the MIDI send. For a hardware route, device channel offsets depend on the active audio configuration. MIDI hardware output selection uses the native track property `I_MIDIHWOUT`. Setting a route describes REAPER’s routing state. Verifying a physical signal requires the configured device. [REAPER send attributes](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetTrackSendInfo_Value)

## Track FX and chains

| Tools | Scope |
| --- | --- |
| `list_installed_fx`, `add_track_fx` | Find installed effects by search text and instantiate an identifier on a track. The optional sibling index chooses an insertion position and defaults to append. |
| `list_track_fx` | Read direct children of the selected chain or container, including GUID, name, preset, bypass/offline state, and parameter and child counts. Follow each container’s GUID to traverse the hierarchy. |
| `transfer_track_fx`, `delete_track_fx` | Move or copy an FX to a track, chain and optional parent container, or delete an FX and its children. Use the GUID returned by a copy for later calls. |
| `set_track_fx` | Bypass/enable, set offline/online, or load a preset by name or zero-based index. |
| `list_track_fx_parameters`, `set_track_fx_parameters` | Read names, identifiers, display strings and normalized values. Set up to 256 distinct parameters per call. Include the optional `ident` in each write to check parameter identity before editing. |
| `get_track_fx_config`, `set_track_fx_config` | Read and set supported native FX configuration strings, including parameter modulation and linking where exposed by the host. Keys are checked for the operation and current FX. |
| `get_track_fx_pin`, `set_track_fx_pin` | Read or set the native I/O mapping for one zero-based input or output pin. In bank 0, the low/high words cover channels 1–32/33–64. In bank 1, they cover 65–96/97–128. |
| `get_track_fx_chain`, `replace_track_fx_chain` | Transfer a root chain as inline native REAPER state, up to 262,144 UTF-8 bytes. Export the target chain to inspect the expected representation. A replacement loads plug-in state and displaces the prior contents. |

Use `chain: "main"` for the ordinary track chain. On a regular track, `"input"` selects the record/input chain. On the master, `"input"` addresses global monitoring FX for inspection. The project revision and undo history apply to the project. Global monitor edits and monitor chain chunk transfer are excluded. Containers require a host that supports their addressing. An unavailable plug-in, parameter identifier, preset or config key can fail even on hosts that support the surrounding operation. The exported root wrapper is `<FXCHAIN` for main or `<FXCHAIN_REC` for input. Empty text clears the selected chain. Import preserves identifiers the target already owns and regenerates other incoming FX identifiers. A standalone FX chain file can use different framing. [FX chain and container addressing](https://www.reaper.fm/sdk/reascript/reascripthelp.html#TrackFX_GetNamedConfigParm) · [FX pin mapping](https://www.reaper.fm/sdk/reascript/reascripthelp.html#TrackFX_SetPinMappings)

For example, call `list_installed_fx` with `{"query":"ReaEQ"}`. Use an exact `ident` from the result to call `add_track_fx`. The returned `fx.fx_guid` identifies that instance. Read its parameters before writing. Treat installed identifiers as opaque strings, including any native display-name qualifier. The host can expose wet mix, bypass and delta as distinct parameter identifiers (`:wet`, `:bypass`, `:delta`). A parameter’s normalized value ranges from 0 to 1. The plug-in supplies its display text and determines its units and discrete steps.

Most FX edits snapshot the entire owning track before changing it. The serialized track must fit within 4 MiB even when the requested parameter change is small. A second track involved in a move must also fit. FX tree traversal is bounded to 4,096 effects per chain and 16 container levels.

Named FX configuration covers supported native keys for renaming, oversampling, PDC, container channel counts, parameter modulation, linking and MIDI learn, plus plug-in-specific values such as supported VST/CLAP state, EQ bands and ReaLimit settings. Command-style keys, file loading and mutating queries such as `container_map.add` are outside the typed config tools.

## Envelopes and automation items

| Tools | Scope |
| --- | --- |
| `list_track_envelopes`, `set_track_envelope` | Discover envelopes by owner and GUID, read point and automation item counts and scaling mode, and change active, armed, visible or separate-lane flags. |
| `ensure_track_fx_envelope` | Get or create a parameter envelope from an FX GUID and parameter index. Use its envelope GUID with the other automation tools. |
| `list_track_envelope_points`, `edit_track_envelope_points` | Read points or submit up to 1,024 inserts, complete-row updates and deletes in one edit. Every index addresses the pre-edit list. |
| `list_track_automation_items`, `create_track_automation_item`, `set_track_automation_item` | Inspect automation items, insert a new or pooled instance, or edit its timeline, playback, modulation, loop, selection and pool settings. |

Point times use project seconds. Point values use the envelope’s native scaling mode. Shapes 0–5 are linear, square, slow start/end, fast start, fast end and Bézier. On point calls, omit `automation_item_index` or use −1 for the underlying envelope. A nonnegative index selects the visible points of the automation item. An edit batch can address a source point once, including when that point appears in multiple loop iterations. REAPER applies the item's baseline and amplitude to the visible values and can clip the underlying values when writing through a modulated item. A shared source propagates edits across pooled instances. Omitting `pool_id` creates a new source and lets REAPER collect underlying points inside the item. [Envelope points in automation items](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetEnvelopePointEx) · [Automation item properties](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetSetAutomationItemInfo) · [Automation item insertion](https://www.reaper.fm/sdk/reascript/reascripthelp.html#InsertAutomationItem)

The host must expose an FX envelope through its owning track before the typed envelope tools can use it. Parameter envelope creation on input FX and nested FX depends on native addressing and track-envelope enumeration; the bridge rejects an envelope it cannot resolve. Global monitoring FX are read-only through these tools.

Set a positive `pool_length_qn` when changing the shared source length. Automation item edits return the properties REAPER retained, including any numeric adjustments REAPER applies. Native Undo can clear point selection on modulated items.

## Coverage boundaries

The typed tools cover project tracks and their containers, routing, FX and automation. The bounded track chunk gives access to additional state that REAPER actually serializes, subject to identity and structural validation. REAPER has no dedicated native automation-item deletion function in the referenced Lua API. There is no typed automation-item deletion tool. Fixed-lane comping, freeze/render operations, take and item FX, live audio meters and sample access, mixer window focus, opening plug-in editors, and interacting with proprietary plug-in dialogs are outside the typed operations listed here. The Lua execution tool also reaches host APIs for track peaks, MIDI note names and lyrics, native FX windows, pin labels and parameter step sizes. REAPER’s own APIs and installed actions determine which operations are available on a given installation. Raw state cannot substitute for invoking a render, processing live audio or interacting with a dialog.

Installed plug-ins, audio devices and host versions determine which workflows can run. For track APIs and actions beyond these typed tools, `execute_lua` can run trusted ReaScript source on the same host. A native state load can instantiate installed plug-ins and restore external media references. For a portable chain, check that the receiving host has the same plug-ins and dependent resources. [Direct Lua execution](lua-execution.md) · [REAPER’s Lua reference](https://www.reaper.fm/sdk/reascript/reascripthelp.html)
