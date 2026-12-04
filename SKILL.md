---
name: mcp-reaper
description: Use mcp-reaper to inspect a live REAPER project and create or edit MIDI notes, channel events, text, SysEx, and packed MIDI source data.
---

# Working with a live REAPER project

Each call operates on the project tab active when REAPER processes it. If the user names a project, call
`get_project_name` with `{}` and check the returned `name` before editing. If it differs, have the user activate
that project. For a connection or bridge error, see the [setup instructions](README.md#install).

## Choose the destination

Call `inspect_tracks` with `{}` to list regular tracks. Each entry has a `name`, a 1-based `index`, and a `track_guid`.
Match the requested track by name or position, then pass its GUID exactly as returned, including braces.
If two tracks match, use their indices to resolve the ambiguity. If the requested track is missing, report that.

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

## Recover from an uncertain edit

If a write times out, the edit may already exist. Check the item or REAPER's Undo History before retrying to avoid
creating a duplicate. Use the new take and event inspection tools to check the actual state. The original insertion
tool's count confirms how many notes were accepted; read the notes to verify their fields.
