---
name: mcp-reaper
description: Use the mcp-reaper MCP tools to inspect the active REAPER project and its tracks, create MIDI items, and insert notes into an item's active MIDI take.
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

## Recover from an uncertain edit

If a write times out, the edit may already exist. Check the item or REAPER's Undo History before retrying to avoid
creating a duplicate. The current tool set supplies an insertion count. Independent note-by-note inspection requires
REAPER's MIDI editor or another readback method available to the user.
