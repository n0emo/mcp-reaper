# Running Lua in REAPER

In v0.1.2, `execute_lua` compiles and runs a Lua source string in REAPER’s own ReaScript interpreter. Use it for operations beyond the typed tools, or when several native calls need to share a track, envelope or other REAPER handle. The code has the privileges of the local REAPER process, including its project, files, installed modules and operating-system facilities. The request directory must be owned by the REAPER user and writable only by that user (Unix mode 0700 or a private Windows ACL), including while no MCP client is connected. The ReaScript polls that directory independently. Give access only to clients you trust with those privileges. [Tool schema](../schemas/execution-tools.json) · [REAPER’s ReaScript guide](https://www.reaper.fm/sdk/reascript/reascript.php)

For example, this call reads the current peak amplitude on the first selected track. `args.channel` is a zero-based track channel. The chunk returns a track GUID that can be passed directly to the typed tools.

```json
{
  "source_name": "selected-track-peak",
  "args": {"channel": 0},
  "source": "local t = reaper.GetSelectedTrack(0, 0)\nif not t then return nil, 'No selected track' end\nlocal guid = reaper.GetTrackGUID(t)\nprint(guid)\nreturn guid, reaper.Track_GetPeakInfo(t, args.channel)"
}
```

With a selected track, `status` is `ok`, `log` contains the GUID and `values` holds the GUID followed by the peak. With no track selected, `values` is `[null, "No selected track"]`. The peak depends on live audio metering. [REAPER track peak API](https://www.reaper.fm/sdk/reascript/reascripthelp.html#Track_GetPeakInfo)

## Arguments and return values

Each call receives its own global namespace, including `_G`, a captured `print`, and `args` (default `{}`). Assigning a global name affects that call. The bridge shares the underlying REAPER API, standard-library tables and loaded modules. Changing those objects can affect later calls and deferred work. `load`, `loadfile` and `dofile` use the call’s environment by default. `source_name` supplies the label in diagnostics.

Use an optional `expected_revision` from a track read to check the active project before entering the chunk. A stale revision rejects the request before execution. Starting any chunk invalidates previous track revisions, including when the chunk only reads data or later errors. When available, the response’s `revision` identifies the project active after execution. Scripts can switch or close tabs.

Return ordinary Lua booleans, finite numbers, UTF-8 strings, arrays and objects. Each top-level Lua return occupies a slot in `values`, including middle and trailing nils. Inside a table, use `mcp.null` for JSON null. It also represents null values within incoming `args`. Use contiguous one-based integer keys for arrays and string keys for objects. An empty table represents an empty object, and `mcp.array()` creates an explicit empty array. Return a GUID, name or numeric readback for a native REAPER handle. Userdata, functions, cyclic or sparse tables have no JSON representation. For an integer that downstream clients must preserve beyond 53 bits of precision, return its decimal string.

| Limit | Value |
| --- | --- |
| Lua source | 1–262,144 UTF-8 bytes, with no embedded NUL |
| Individual JSON argument string values | 262,144 UTF-8 bytes |
| Whole bridge request | 1 MiB, including JSON escaping and envelope |
| JSON container depth for arguments and returns | 12 |
| Entries per JSON container | 4,096 |
| Top-level return slots | 64 |
| Encoded `values` | 262,144 bytes |
| Captured `print` output | 16,384 UTF-8 bytes. `log_truncated` indicates clipping. |
| Error diagnostic | 8,192 UTF-8 bytes |
| Source and undo labels | 128 UTF-8 bytes each |

`print` captures the chunk’s synchronous output. `reaper.ShowConsoleMsg` writes to REAPER’s own console. A script that needs a native action identity, action context, or its own deferred lifecycle can run as an installed REAPER action. For a registered script in the main section, resolve its named command with `reaper.NamedCommandLookup`, check the returned command ID and invoke `reaper.Main_OnCommand`. Its native launch can return before its deferred work ends. The immediate Lua tool response covers only the submitted chunk. [REAPER action context and deferred scripts](https://www.reaper.fm/sdk/reascript/reascript.php#advanced)

## Completion, errors and undo

| Status | Meaning |
| --- | --- |
| `ok` | The synchronous chunk returned and its results converted to JSON. |
| `compile_error` | Lua could not compile the source. `started` is false. |
| `runtime_error` | Execution started and the chunk, instruction budget or cleanup reported an error. Read `error` and any captured `log`. Earlier changes can persist. |
| `result_error` | The chunk ran, but a return value could not be represented within the output limits. Its side effects can persist. |

The three error statuses carry an empty `values` array. Read `status` even when MCP successfully delivers the structured response. If the transport times out after dispatch, the source may have run or may still be running. Inspect the affected project or external state before considering a retry.

`execute_lua` accepts `timeout_ms` (an integer from 1 through 60,000) to override
the server's response wait for one call. Omitting it uses `--timeout-ms`, whose
default is 3,000 ms. This option does not interrupt execution, cancel a native
call or undo its effects. For example, add `"timeout_ms": 15000` when a trusted
synchronous operation is expected to take 8–10 seconds. Use `start_lua_job` for
cooperative work whose status you need to poll; even a job cannot preempt a
blocked native call. [Transport waits and discovery](transport-and-instances.md)

Supply `undo_label` to group applicable changes to the starting project. Keep that tab active until the chunk returns if you need the labeled Undo entry. Switching tabs during execution can prevent REAPER from retaining the entry, and closing the starting project ends access to its undo history. When a script manages its own blocks, omit `undo_label`. File writes, playback, edits to other tabs and deferred callbacks have separate lifetimes. Earlier changes can remain after an error.

An optional `instruction_limit` of 1,000 through 50,000,000 provides an approximate Lua instruction budget. It uses a temporary count hook on the current Lua thread. The executor restores the previous Lua hook after the call. If a native hook already occupies the thread and Lua cannot restore it, a request with an instruction budget is rejected before the chunk runs. A blocked native call, new coroutine, process launch or deferred callback can outlive the budget. The stdio timeout limits how long the client waits for a reply. [Lua debug hooks](https://www.lua.org/manual/5.4/manual.html#pdf-debug.sethook)
