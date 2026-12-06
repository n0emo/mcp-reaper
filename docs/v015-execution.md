# Journaled edits, section actions and API adapters

## Submit and recover an edit request

Send `apply_edit_request` with a caller-generated `request_id`, the originating `target.instance_id`, and the ordered
`steps`. Carry `target.project_id` to select a specific tab. Supply an outer `expected_revision` from
`list_projects` to guard the whole request. Keep target selection on the outer request. [Tool schemas](../schemas/v015-tools.json)

```json
{
  "request_id": "a-mix-edit-20261205-01",
  "target": {
    "instance_id": "<instance-id>",
    "project_id": "<project-id>"
  },
  "expected_revision": "<project-revision>",
  "undo_label": "Mute intro track and mark cue",
  "steps": [
    {
      "tool": "set_track",
      "arguments": {
        "track_guid": "{8F1672E7-7180-4571-A56D-C4F914F3340A}",
        "properties": {"mute": true}
      }
    },
    {
      "tool": "create_project_marker",
      "arguments": {"kind": "marker", "start_seconds": 2.5, "name": "Cue"}
    }
  ]
}
```

The bridge checks the outer revision immediately before dispatch and serializes requests on the REAPER thread.
For tools that need a project revision, the bridge supplies the current one when a step omits it. An explicit
revision in a later step can become stale because of an earlier step. MIDI steps use take revisions from MIDI
reads. A `call_api` step's `expected_revision` refers to the API catalog. Obtain any newly created GUID from the
outcome before building a subsequent request that refers to it.

Use `get_edit_request` after reconnecting or losing a response. The originating bridge records the payload before
dispatch and stores the outcome separately. To recover a record from a different bridge sharing the spool, pass
the original `origin_instance_id`. The original project tab may be closed. To retry, use the original request ID,
target and arguments on the original instance. A repeat returns the saved outcome before checking current project
state, including after a bridge reload. Different payloads conflict. Request IDs that differ only in letter case
also collide.

| State | Meaning |
| --- | --- |
| `completed` | All step calls returned. A step that started background work returns that work's ID or status. |
| `failed` | A check or step failed with no reported residual change. After a native rollback, earlier successful steps carry the `rolled_back` status. |
| `partial` | A step may have applied effects before returning an error, or the bridge could not confirm the group's Undo result. |
| `running` | The originating bridge has recorded dispatch and still appears to be working. |
| `unknown` | Dispatch was recorded and the bridge cannot recover a complete result. Inspect affected state before issuing a new request. The original ID remains reserved while its journal exists. |
| `missing` | The selected origin has no journal for the ID. Verify the spool and originating instance. |

Stored results preserve the original session, IDs and revision values. Returned resource handles can expire while
the result stays readable. A full REAPER restart can create a new instance identity. Recover using the old
`origin_instance_id` and a live bridge sharing the spool. Records can contain Lua source, arguments, paths and
results. Keep the private journals for the duration of any retry window. Recovery depends on the journal files
remaining readable after interruption.

### Journal limits and retention

New edit journals are private `0600` files written atomically. A request reserves room for both its started
record and the maximum outcome before dispatch. Limits are **2 MiB per journal file**, **512 files**, and
**128 MiB total per instance edit-request directory**. Admission checks these limits at startup and immediately
before every new request; if pinned evidence fills them, the new request is rejected before dispatch with no
started record written. The outcome reserve is 1.5 MiB.

A completed, failed or partial outcome is retained for **24 hours** after its last journal update. At startup and
before each new admission, both files of a validated terminal pair are removed together after that window. Live
requests, `unknown`/uncertain outcomes, malformed or legacy records without version/timestamps, and foreign files
are never removed by age. They pin the quota until an operator or validated dead-instance cleanup resolves them.
After the 24-hour window an ID may be reused; retained outcomes do not provide permanent deduplication. Records
outside the window can therefore return `missing` rather than the old outcome.

## Group project edits

Two or more steps, or one step with an `undo_label`, use a native project Undo block. The group runs in one tab
and stops on the first failure. It requires the target project to be out of recording mode. Supported steps
include legacy MIDI creation, revision-guarded MIDI source editing, track creation, `set_track`, moving and
deleting tracks, folders, groups, routes, project notes, markers, tempo markers, empty items, item edits, splits,
deletions, take properties, and stretch markers.

On failure the bridge invokes native Undo only when the newest Undo entry carries the unique rollback label
written by that request. A failure during first-step validation leaves the previous Undo entry intact. Native
Undo may retain a redo entry for a reverted group. [REAPER Undo APIs](https://www.reaper.fm/sdk/reascript/reascripthelp.html#Undo_BeginBlock2)

Journal operations such as `set_transport`, `save_project`, `run_action` and `execute_lua` as individual steps.
The `external_effects` list identifies effect categories that may have been reached, such as `file_io`,
`transport`, `ui`, `plug_in`, `background_work` or `unclassified`. Inspect the step result and the affected
state to confirm what happened. Project Undo covers state REAPER captures. Files, recording output and effects
triggered by arbitrary Lua, native actions or plug-ins have their own lifetimes.

## Dispatch an action in its section

Use `search_actions` to find the command and section IDs for your installation. Supply the section ID to
`get_action_state` or `run_action`. Both accept `main`, `midi_editor`, `midi_event_list` and `media_explorer`
as aliases. Command numbers belong to a section. The bridge resolves named commands on the target host and
checks the resolved number against the section.

| Section | Dispatch and prerequisites |
| --- | --- |
| Main, 0 | `Main_OnCommandEx` receives the target project. |
| MIDI Editor, 32060 | The active editor must show a piano roll for a take in the target project. |
| MIDI Event List Editor, 32061 | The active editor must show the event list for a take in the target project. |
| Media Explorer, 32063 | Requires js_ReaScriptAPI and a visible Media Explorer docked under the current instance's main window. Target the active project. |
| Other installed sections | Use `get_action_state` to resolve the command and inspect its toggle state. |

Use `open_midi_editor` with a take GUID to establish the editor context. Supply the same GUID as
`expected_take_guid` when inspecting or dispatching an editor command. The bridge checks the editor's
mode and project, then calls `MIDIEditor_OnCommand` on its window. Open or focus the relevant window
before a section-specific call. [REAPER MIDI editor API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#MIDIEditor_OnCommand)

`toggle_state` is off (`0`), on (`1`) or unavailable (`-1`). `interaction` identifies the built-in
Open Project and Save Project As dialogs and the built-in prompt that runs inside custom actions. Other
actions report `unknown`. `dispatched` acknowledges delivery to the host API. An action can open a modal
dialog or continue as deferred work. A modal dialog can block the bridge and delay the journal outcome.
[REAPER action list guide](https://dlx.reaper.fm/userguide/REAPER%20main%20changes%20669%20to%20673.pdf#page=40)

## Use a provider adapter through discovery

`describe_api` and `search_apis` include `adapter` metadata for recognized routes. Provider availability
comes from installed exports. The [wire format](v013-tools.md) describes handles and tagged arguments.

| Provider | Adapter contract |
| --- | --- |
| REAPER audio accessor | `CreateTrackAudioAccessor` and `CreateTakeAudioAccessor` return an owned `reaper.audio_accessor` handle. The bridge checks the target project and object's lifetime. `DestroyAudioAccessor` or `release_resource` disposes of it. The handle expires on owner deletion, project closure or bridge reload. |
| REAPER sample buffer | `GetAudioAccessorSamples` accepts a managed accessor and a `reaper.array` with capacity for channels multiplied by frames. Pass rate in Hz, start in seconds and frames per channel. The bridge caps requests at 262,144 interleaved samples. |
| SWS fast string | `SNM_CreateFastString` returns an owned `sws.fast_string` handle. Read it with `SNM_GetFastString` or `SNM_GetFastStringLength` and fill it with `SNM_SetFastString`. These strings hold at most 262,144 bytes without embedded NUL. Use `SNM_DeleteFastString` or `release_resource` to dispose of the object. |
| ReaImGui size callback | `start_reaimgui_size_callback` starts a managed native action that attaches an EEL callback for one window frame. It verifies provider invocation and detaches the callback. Read the outcome through `get_native_script`. Missing prerequisites yield `available: false`. |
| REAPER lifecycle callbacks | Use `start_native_script` for `defer`, `runloop` and `atexit` in an independent native action. |

For a take accessor, resolve the take GUID with `resolve_resource`, then call `CreateTakeAudioAccessor` with
the tagged handle. Obtain an array handle from `new_array` and pass it to `GetAudioAccessorSamples`. If the
native status shows that samples were written, read the buffer with `call_api` using namespace `reaper.array`,
name `table` and the array handle as the first argument. Compare with `read_audio_samples` for the same take
and range. Release the array and accessor handles afterward. [REAPER audio accessors](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetAudioAccessorSamples)

Keep adapter resources under bridge management until release. Trusted Lua can allocate and own other provider
objects using each provider's lifetime rules. Adapter metadata describes the concrete functions above.
[SWS fast strings](https://github.com/reaper-oss/sws/blob/master/ReaScript.cpp) ·
[ReaImGui size callback](https://github.com/cfillion/reaimgui/blob/master/api/window.cpp) ·
[js_ReaScriptAPI](https://github.com/juliansader/ReaExtensions)

Run `python3 scripts/test-v015.py` to exercise the stock host in a temporary REAPER profile. Add
`--user-plugin /path/to/extension` for each optional provider. The suite prints which optional branches ran.

On 2026-12-05 the suite passed on REAPER 7.86 for macOS ARM64 in both a stock profile and a profile
with SWS 2.14.0.7, ReaImGui 0.10.0.5 and js_ReaScriptAPI 1.310. The stock run verified actual request
timeout and recovery, grouped Undo and rollback, native sample readback, accessor expiry and MIDI editor
targeting. The extension run verified fast-string cleanup, a real EEL size callback followed by detachment,
and Media Explorer command 42026 with independent toggle-state readback. The js_ReaScriptAPI 1.310
manifest supplies Linux x86-64 and macOS ARM64 libraries. Its published builds lack Linux ARM64.
[js_ReaScriptAPI 1.310 package](https://github.com/ReaTeam/Extensions/blob/master/API/js_ReaScriptAPI.ext)
