# MIDI editing in v0.1.1

Use `list_midi_takes` to locate a take, `list_midi_events` to read its events and revision, and `edit_midi_events` to submit changes. All three operate in the REAPER project tab that is active when the bridge handles the request. The four v0.1.0 tools retain their existing contracts. In particular, `create_midi_notes` takes an **item** GUID and places notes in its active take using quarter notes relative to the item start. The seven v0.1.1 tool descriptors include their complete input and output schemas. [Machine-readable tool schemas](../schemas/midi-tools.json)

| Tool | Use |
| --- | --- |
| `list_midi_takes` | Find MIDI takes, including inactive takes and takes in items with multiple takes. Optional `track_guid` and `item_guid` filters intersect. Results follow REAPER's regular track, item and take order. |
| `get_midi_take` | Inspect an individual take's item placement, source start offset in seconds, playback rate, loop setting, source end tick, revision and native event counts. |
| `convert_midi_positions` | Convert 1–1024 positions from one input unit into all four units, preserving input order and fractional ticks. |
| `list_midi_events` | Read a page of notes, channel events, or text/SysEx events. Each row has an `index` within its own family. |
| `edit_midi_events` | Insert, update and delete events of one family in a single guarded undo step. |
| `get_midi_raw` | Read the entire packed REAPER MIDI source as hexadecimal bytes. |
| `replace_midi_raw` | Replace that source in one guarded undo step. |

## Timing and source identity

`ppq` counts ticks in the take's MIDI source. `project_qn` counts project quarter notes. `project_seconds` uses REAPER's project timeline in seconds. `item_qn` equals project quarter notes minus project quarter notes at the item's start. Conversions use the host's tempo map and take mapping. A conversion can yield fractional ticks and positions outside the visible item. For a musical edit, round the converted PPQ positions to integer ticks and give each note at least one tick of duration. [REAPER tick and time conversions](https://www.reaper.fm/sdk/reascript/reascripthelp.html#MIDI_GetPPQPosFromProjQN)

Source edits use positions from zero through `source_end_ppq` inclusive. A trimmed item may expose only part of its source. Loop occurrences refer to the same underlying events and pooled takes can share that source. Reading a repeated item lists each source event once. Changing its source affects each occurrence that plays those ticks. Use the source end and take mapping when placing events in a loop.

## Reading and editing events

The list tools accept a zero-based `offset` (default 0) and `limit` (1–256, default 128). Each returns the total number of matching rows. An offset at or beyond the total yields an empty page. For event listings, copy the first page's `revision` into `expected_revision` on subsequent requests. A revision is an opaque string. Project changes can invalidate it even when the take's event count stays the same.

Each edit accepts `take_guid`, `expected_revision`, `kind`, and any combination of `insert`, `update` and `delete` with 1–1024 operations in total. An insert row specifies every event field. An update row also includes its original zero-based `index`. A delete entry is a zero-based index. Each index can appear at most once across updates and deletes. Every index addresses the pre-edit revision. Each successful edit reports the counts and current revision. Read the new rows to obtain their current indexes.

| Kind | Fields in addition to `selected` and `muted` |
| --- | --- |
| `note` | `start_ppq`, `end_ppq` (strictly later), `channel` (1–16), `pitch` (0–127), `velocity` (1–127). |
| `channel` | `ppq`, `status`, `channel` (1–16), `data1`, `data2` (0–127), `shape` (0–5), `tension` (−1 through 1). |
| `text_sysex` | `ppq`, `type`, `data_hex`. Type −1 carries a SysEx body with the leading F0 and trailing F7 removed. Types 1–14 carry MIDI text bytes, and type 15 carries REAPER notation. Note-attached notation must refer to an existing note at its tick. |

Channel status is the decimal status byte with the low channel nibble cleared. Hex strings accept either case and contain two digits per byte, with no separators.

| Status | Message | data1 | data2 |
| --- | --- | --- | --- |
| 160 (A0) | Polyphonic key pressure | Pitch | Pressure |
| 176 (B0) | Control change | Controller | Value |
| 192 (C0) | Program change | Zero-based program | 0 |
| 208 (D0) | Channel pressure | Pressure | 0 |
| 224 (E0) | Pitch bend | Low seven bits | High seven bits |

For pitch bend, the unsigned 14-bit value is `data1 + 128 * data2`, with center at 8192. Shape values in ascending order are square, linear, slow start/end, fast start, fast end and Bézier. Set `tension` to zero for shapes 0–4. REAPER stores program changes with shape 0. A text/SysEx write accepts up to 16,384 payload bytes per event within the overall request limit. Native text/SysEx reads may expose an unknown meta-event as type −2 with an empty `data_hex`. Its complete bytes are available through the raw tools. [REAPER channel-event API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#MIDI_GetCC) · [REAPER text and SysEx types](https://www.reaper.fm/sdk/reascript/reascripthelp.html#MIDI_GetTextSysexEvt)

For example, to move an existing note to tick 240 and mute it, submit the current values of its other fields with the new position and mute flag. Substitute the take GUID, revision and index from your read.

```json
{
  "take_guid": "{B6029FE9-EB48-4AE8-8417-E2D8452A1C00}",
  "expected_revision": "revision-from-list_midi_events",
  "kind": "note",
  "update": [
    {"index": 0, "start_ppq": 240, "end_ppq": 480, "channel": 1,
     "pitch": 60, "velocity": 96, "selected": true, "muted": true}
  ]
}
```

The same read–edit sequence supports transpose, quantize, humanize, selection, muting and velocity changes. For quarter-note grids, calculate the desired positions in project or item quarter notes and convert them to source ticks. Submit all computed updates together. The bridge validates the batch before mutation, preserves the original event buffer for rollback, and sorts after typed edits. A stale revision requires a fresh read. If a write times out, inspect the take before retrying.

## Packed MIDI

`get_midi_raw` and `replace_midi_raw` transfer a full source of up to 262,144 decoded bytes (524,288 hex characters). Start with a read and preserve unfamiliar records when changing the stream. Each packed record contains a signed little-endian 32-bit delta in ticks, one flags byte, an unsigned little-endian 32-bit message length, and that many message bytes. The message length and offset fields occupy four bytes each, with no padding. Accumulate deltas from zero to get source PPQ. A zero-length message can serve as a spacer. The flag byte encodes selection, mute state and CC shape. REAPER also represents Bézier curve data with an adjacent meta-event. [REAPER packed MIDI format](https://www.reaper.fm/sdk/reascript/reascripthelp.html#MIDI_GetAllEvts)

A replacement must contain complete records within the original source tick range. Preserve the final record's absolute tick, flags and message to retain the source length. Keep record order for simultaneous messages and any companion metadata. Raw replacement verifies the order, absolute ticks, flags and bytes of the stored messages. REAPER can coalesce redundant empty spacers. If REAPER changes or discards a requested message, the bridge rolls back the edit. This route also covers note-off velocity, opaque meta-events, host-supported system messages and MIDI 1.0 channel messages used by MPE. The format is REAPER's native packed MIDI, distinct from a Standard MIDI File or MIDI 2.0 Universal MIDI Packets.

Before a MIDI undo block, the bridge checkpoints prior untracked native/script changes when needed. This keeps Undo of
the MIDI edit separate from those changes. Native checkpoints can replace pending redo history.
