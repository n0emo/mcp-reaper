# Media, transport, render and UI workflows

Call these tools against an active project or an explicit project tab from `list_projects`. Reads return an opaque
`revision` unless the tool returns a job or artifact range. Pass it as `expected_revision` for edits and subsequent
pages. Native edits follow the project's Undo History. Transport, arrange views and native actions follow REAPER's own
Undo and UI behavior. [Tool schemas](../schemas/workflow-tools.json)

## Items and takes

1. Use `list_items` or `get_item` for item GUIDs, project-time position, length, fades, item notes, loop state, selection
   and active take. Pages use a zero-based offset and report `next_offset` when more rows remain.
2. Use `create_empty_item` for a take-less item, `import_audio_item` for a sampled-audio file with one take, or
   `add_audio_take` to attach a sampled-audio file to an existing item. Paths are absolute local paths. An import uses the
   source length by default and references the file in place.
3. Use `set_item` to move or trim the item, change tracks, adjust gain and fades, or edit item state. Position and length use
   project seconds. For a head trim that preserves timing in the source, also calculate the corresponding source offset
   change and apply it with `set_take`. Use `split_item` to split at a point strictly inside the item and obtain the two
   resulting GUIDs. `delete_item` deletes the item and its takes.
4. Use `list_takes` and `get_take` for active and inactive takes, including MIDI takes. Take rows include the native source
   type and path, source length unit, channel count, sample rate and section/reverse properties when available. `set_take`
   edits playback properties or activates a take. `set_take_source` replaces a sampled-audio take's source while retaining
   item bounds, source offset and take identity. MIDI event and pooled-source editing use the MIDI tool contracts.
   [MIDI tools](midi-tools.md)
5. Use `list_stretch_markers` before editing a stretch marker index. Omit `index` from `set_stretch_marker` to insert.
   `take_seconds` is relative to the take and uses REAPER's native play-rate-scaled coordinates. `source_seconds` is
   relative to the source file. `delete_stretch_markers` deletes a contiguous zero-based range.
   [Native stretch marker API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#SetTakeStretchMarker)

Item and take gain is linear. Take pan is in the range from −1 to 1 and pitch is in semitones. A fade or item/source length
change can expose or hide loop repetitions. Check the source mapping and resulting bounds after editing.

## Take FX

Use `list_installed_fx` for an installed effect's `ident`, then `add_take_fx` to place it at a zero-based position.
`list_take_fx` lists the root chain or direct children of a container identified by `parent_fx_guid`. Effects in
containers have the same GUID addressing as root effects. `transfer_take_fx` copies by default or moves with
`move: true`, using the final destination position. `delete_take_fx` deletes the selected effect and all descendants
when the effect is a container.

`set_take_fx` sets bypass, offline and preset-index state. Read `list_take_fx_parameters` for normalized values and
native parameter identifiers. `set_take_fx_parameter` reports the plug-in's accepted value, including any
quantization. `get_take_fx_config` reads supported host names and container configuration. `set_take_fx_config` edits
the schema's named options where the plug-in and installed REAPER build support them. Pin maps use unsigned low/high
32-bit masks, with an optional second 64-channel bank. [Native take FX API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#TakeFX_GetCount)

`get_take_fx_chain` exports the complete native TAKEFX block as hexadecimal bytes. `replace_take_fx_chain` accepts
the block or an empty string to clear the chain. It checks other take chains for incoming FX GUID collisions and checks
the rest of the item state after replacement. Keep a copy of the original bytes before replacing a chain. Use
`transfer_take_fx` to copy effects within a project so REAPER assigns fresh GUIDs. Native plug-in state requires the
corresponding plug-in on the target host.

## Audio sampling and analysis

Use `get_audio_bounds` to discover the native accessor time coordinates for a track or sampled-audio take. Track
accessors use project time and take accessors use take-local accessor time. `read_audio_samples` reads at most 512
interleaved frames. Supply an explicit sample rate of 8,000 to 192,000 Hz and 1 to 8 channels. Accessors represent
REAPER's immediate pre-FX signal. [Native audio accessor API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetAudioAccessorSamples)

For an item starting at project second 5 with a source offset of 0.2 seconds and a play rate of 1.5×, take accessor
time 0.125 corresponds to project time 5.125 and source time 0.3875 when the take has no stretch markers.

`start_audio_analysis` scans the accessor in bounded main-thread blocks and returns a job. Poll `get_job` for the
result or use `cancel_job` to release the accessor. Analysis accepts up to 8,000,000 interleaved samples. The result gives
per-channel peak, RMS, DC offset, clipped-sample count, processed frames and source coordinates. Each waveform channel
contains an ordered binary string in `waveform_f32le` with two little-endian 32-bit floats per bin, minimum followed by
maximum. Decode the tagged Lua value as hexadecimal for a bytes tag or UTF-8 bytes for a string tag. A project change
during the scan can invalidate the accessor and fail the job. [Typed job result format](v013-tools.md)

## Rendering

Read `get_render_settings` and use `set_render_settings` for the output directory, pattern, source flags, bounds,
channel count, sample rate and native format. For example, `format: "evaw"` selects the default WAV sink and
`bounds_flag: 0` uses `start_seconds` and `end_seconds`. Settings reads also list REAPER's predicted output paths.
Up to 1024 targets and 512 KiB of target path text are returned; `target_count` is the total native count and
`targets_truncated` is true only if those response bounds omit paths. Set `directory: ""` to restore REAPER's default render directory. Nonempty directory values must be absolute paths.
[Native render settings](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetSetProjectInfo)

`start_render` requires a saved project path, an absolute output directory, and one or more
predicted sampled-audio outputs. Native wildcard patterns such as `$region` and `$track` are supported,
with up to **128 outputs and 64 KiB of absolute target paths in total** per job. Larger plans can appear in the
settings preview but are rejected before REAPER starts. The job captures unsaved edits in a temporary project
beside the saved project so relative source paths still resolve. A separate REAPER process renders to a unique hidden
staging directory in the private bridge spool with a private copy of the host configuration and scan caches. It uses the installation's effects,
presets and plug-in resources with a private startup script directory. Third-party plug-ins need to load and render in that
worker environment.

The job checks each staged file's media properties and SHA-256 digest before publishing the output at the predicted path
without overwriting an existing file. Concurrent renders targeting the same path can both start and at most one publishes.
The publisher runs in a separate process. Cancellation can leave staging files if rollback cannot be verified.
Worker deadlines default to 600 seconds.

Linux and macOS use the bundled Rust publisher without Python. The destination filesystem must support hard links
and directory synchronization. Windows publication requires Windows PowerShell 5.1+ (.NET) and NTFS with hard links.
Native Windows managed rendering remains unqualified. The Windows worker uses `taskkill`. The macOS worker uses the available
native process tools and signals the REAPER process directly where `setsid` is unavailable.

The completed job returns `artifact` for a single output, or `artifacts` and `count` for multiple outputs.
Each artifact includes its ID, path, byte count, SHA-256, audio format, sample rate, channels and duration.
`read_render_artifact` reads up to 65,536 bytes as hexadecimal at a byte offset. The handle is scoped to the originating
live project and retained in memory for up to an hour, with a 4096-artifact cache. The destination file remains on disk.
The range reader checks file size. Compare the assembled payload's SHA-256 with the completed job when other applications
can change the published file.
Multi-file publication is not atomic as a set; a worker crash can leave a partial set.
See [multi-output rendering](render-multi-output.md) for wildcard usage, no-overwrite publication,
rollback, staging cleanup and platform limitations.

## Transport and native UI

`get_transport` returns the edit cursor, audible playback position, repeat and state bits.
`set_transport` can set repeat, position the edit cursor, seek live playback and dispatch play, pause, stop or record.
Recording requires an armed regular track and the host's configured input. Record start or stop may prompt according to
REAPER preferences. Check transport state after dispatch. Transport commands use REAPER's interactive action timing.

Use `get_ui_state` for arrange visibility, mouse coordinates, selection counts and the active MIDI editor's take.
`set_arrange_view` changes the visible time range. `open_midi_editor` selects the owning item and opens its active MIDI
take. `show_take_fx_window` opens or closes the take FX chain or a floating plug-in window.

`get_action_state` resolves a numeric command or named action and reports its toggle and available context.
`run_action` dispatches within Main, MIDI piano roll or MIDI event list. MIDI editor actions require the corresponding
editor mode focused on a take in the target project. The tool reports whether the starting project still exists and
returns a revision when it does. Action dispatch can open modal dialogs, change other parts of REAPER or defer follow-up
work. The completion of a dispatched call and the completion of a native action can occur at different times.
