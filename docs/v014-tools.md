# Installed APIs, actions and native ReaScripts

Use the same `target.instance_id` throughout discovery and execution. For project work, carry the intended `target.project_id` as well. Each running installation can have different functions, action IDs, extensions and versions. [Project selection and typed values](v013-tools.md)

Version 0.1.5 adds discovery filters, module manifests, retained inventory snapshots, and qualification profiles. [Inventory history and qualification](v015-discovery.md)

## Search an installation

| Tool | Use |
| --- | --- |
| `search_apis` | Search Lua symbols. Narrow by `namespace` or `provider`. |
| `search_actions` | Find commands, including registered scripts and custom actions, by text and optional numeric `section_id`. |
| `search_extensions` | Inspect extension libraries and recognized providers. Compare installation evidence, runtime availability and detected versions. |
| `describe_api` | Look up an exact symbol and inspect its signature and provenance. The default namespace is `reaper`. |
| `refresh_api_inventory` | Rescan and compare with the previous snapshot. Supply an existing local file with `help_path` to select its signature data. |
| `call_api` | Invoke one installed function using positional wire values and receive its Lua return values in order. |

The first search builds a snapshot from the running host. Each search returns `entries`, the filtered `total`, `offset`, `next_offset` and an opaque catalog `revision`. Pass the current revision as `expected_revision` on subsequent pages, with the same filters, and finish when `next_offset` is null. Refresh after installing a provider or registering an action. Counts of additions, removals and changes are grouped by catalog.

Discovery reads existing local help whose generated build matches the running host. Use `refresh_api_inventory` with `help_path` to select a specific file. Runtime discovery also works without help. Each descriptor records its source, REAPER build and, when available, the help path, build and digest. A matching build can be shared by different installations with different extension versions. Refresh the metadata from the intended installation when signatures change. [REAPER’s documentation guide](https://www.reaper.fm/sdk/reascript/reascript.php#documentation)

When matching local help is unavailable, documented stock symbols can use a
bundled generated catalog for the same application build. Its provenance is
`bundled_help`, with its documented build and digest; other builds require
matching local help or a regenerated catalog. `documentation` preserves bounded help prose, including
documented flag bitmasks. [Metadata sources and regeneration](api-metadata.md)

For conventional declarations, `parameters` and `results` describe each position in order. A null descriptor means the metadata is unknown. An empty array records a known empty list. Runtime-only exports can have a null signature. Documented symbols can be unavailable at runtime. Check `available`, `callable` and `call_limitation` before invoking a symbol.

Extension evidence can include a library file in the profile's `UserPlugins` directory and known exported functions. A library can be installed while runtime availability or version remains unconfirmed. Functions whose provider cannot be identified carry `provider: "unknown"`. For actions, resolve a named command on the receiving host before using its numeric command ID, and select the section's execution context. [Action lookup](https://www.reaper.fm/sdk/reascript/reascripthelp.html#NamedCommandLookup)

For example, describe `GetTrackName` in the `reaper` namespace. Pass a track handle obtained through `resolve_resource` as its argument. The call returns the native success flag and name as two wire values. `expected_revision` on `call_api` refers to the catalog snapshot. The result's `revision`, when present, refers to the project. Functions execute in the bridge Lua state. A direct `gfx` call operates on the bridge’s graphics context. Use a native script to keep an independent window and its event loop alive. [Wire format and handles](v013-tools.md) · [GetTrackName](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetTrackName)

A successful native call can return a false or nil value according to the host function’s contract. Inspect the returned values as well as the invocation status. A `runtime_error` or `result_error` after dispatch can follow a project edit or other side effect. Inspect the affected state before retrying.

## Run a native action

Use `start_native_script` when a Lua program needs its own native action context, event loop or window. Supply trusted Lua in `source`, an optional diagnostic `source_name` and optional positional wire `args`. The bridge registers a Main-section ReaScript. REAPER starts it in a separate Lua state, where it can use `reaper.get_action_context()`, native `defer`, `atexit`, `gfx` and installed extension functions. Extension callbacks run according to that extension's rules and lifetime requirements. [Registering ReaScripts](https://www.reaper.fm/sdk/reascript/reascripthelp.html#AddRemoveReaScript) · [Action context](https://www.reaper.fm/sdk/reascript/reascripthelp.html#lua_get_action_context)

```lua
local title = mcp.args[1] or "Meter"
gfx.init(title, 240, 80)
reaper.atexit(function() gfx.quit() end)
local function draw()
  gfx.x, gfx.y = 12, 12
  gfx.drawstr(string.format("Play position %.2f s", reaper.GetPlayPosition()))
  gfx.update()
  if gfx.getchar() >= 0 then reaper.defer(draw) end
end
draw()
```

Read `script.script_id` from the start result. Use `get_native_script` to poll one script, `list_native_scripts` to discover retained records, `stop_native_script` to request termination, and `forget_native_script` to discard a terminal record. A stop request can complete after the call returns. Poll until the script reaches a terminal state. A blocked native call or modal dialog can delay REAPER's own event loop and bridge responses. [Native script schemas](../schemas/native-script-tools.json)

Native-script journals and callback observations are private per-instance records. Admission is bounded to 64
records and 64 MiB of known journal/wrapper/callback content; pinned evidence refuses a new launch. Completed,
failed and stopped records, their wrappers and callback observations are removed after 24 hours when cleanup has
already succeeded. Lost, active, malformed and unknown records remain pinned.

Script arguments cross a Lua-state boundary. Pass strings, numbers, booleans, nil or serializable tables. For a live object, pass its stable identifier and resolve it in the native state. Each script can create and retain its own extension objects, closures and coroutines within its own lifetime. Use `mcp.project` when the work belongs to the project selected at launch. Host functions that implicitly use the active project or window follow the host's current UI state.

The manager reserves the relaunch flags in `reaper.set_action_options`. On hosts with native auto-termination, it verifies the action identity and running token before relaunching the same action to stop it. Other action options pass through. When the originating project closes or the bridge session ends, the manager requests termination. Deferred callbacks check the originating project before running. Registered `atexit` handlers run during shutdown. REAPER observes termination when it regains control. [REAPER action options](https://www.reaper.fm/sdk/reascript/reascripthelp.html#lua_set_action_options)

A script can move through `starting`, `running` and `stopping`. Normal exit yields `completed`, a requested termination yields `stopped`, and a recorded error yields `failed`. If process identity proves the host exited before recording an outcome, the journal reports `lost`. An unconfirmed, stale owner can be reported as `unreachable`. A different live bridge sharing the same spool can read the original journal by script ID. For a live script, send stop to its originating instance. Listing with an explicit instance selects that instance’s records. A terminal script's action registration and wrapper are cleaned up automatically. Its status journal remains available until forgotten.
