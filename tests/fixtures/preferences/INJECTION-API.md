# Preference module test injection contract

`scripts/test-preferences.py --offline` exercises the production
`bridge/mcp_reaper_preferences.lua` with a deterministic Lua fake backend. The
fake backend is never part of the shipped registry and is never selected by
production code.

The production module owns all preference semantics (registry validation,
codecs, revisions, guarded dispatch, quarantine). The test layer only supplies
native state and records calls, so a conformance failure is a production
failure rather than a duplicate implementation in the test.

## Constructor

`bridge/mcp_reaper_preferences.lua` returns a table with a public constructor:

```lua
local preferences = dofile("bridge/mcp_reaper_preferences.lua")
local instance = preferences.new(environment)
```

`environment` is a plain Lua table. The production runtime passes the same
fields, with `backend` omitted so the native adapter is used.

| Field | Meaning |
| --- | --- |
| `json` | `mcp_reaper_json` module (arrays/objects/null are unambiguous). |
| `check` | The bridge `check(condition, message)` function. Argument/envelope failures may raise it; startup failures are also allowed to raise. Domain outcomes for a known tool must be typed results, not raises. |
| `common` | Existing bridge common table; `utf8_string` is used by the native adapter and tests. |
| `instance_id` | Exact registered bridge instance ID for this constructed module. |
| `session_id` | Bridge session ID. A new construction simulates a reload and must not reuse old observation tokens. |
| `new_id` | Opaque ID generator used for registry revisions and observation generation tokens. Tests inject a deterministic monotonic generator. |
| `registry` | Active per-profile registry table in `registry.schema.json` shape. Production defaults to `mcp_reaper_preference_registry.lua`. |
| `known_registry` | Optional catalog used only to distinguish `profile_mismatch`: a map or list of entries that are known for other profile IDs/inventory revisions. Omit for production. |
| `host` | A table or zero-argument function returning `{ini_path = ..., profile_id = ..., inventory_revision = ..., providers = ...}`. Production obtains these from `reaper.get_ini_file()` and the retained inventory. Tests provide a deliberately non-canonical path and may change it between calls on one constructed instance. |
| `backend` | Optional native backend override. Omit in production. Tests always provide it. |
| `native` | Optional alias for `backend`; a backend that exposes the same methods either way is accepted. |

The constructor must be the only way the module acquires a backend. A test
that supplies `backend` must observe every native read/write through it; if the
module silently uses `reaper.*` instead, the offline runner fails with
`injection_not_honored`.

`instance.reload(environment)` is optional. If present it must behave like a
new construction for sessions/registry/profile changes. The runner also
constructs a fresh instance for those cases and does not require `reload`.

## Instance surface

`instance.handlers` (or the returned instance itself) exposes:

```lua
list_preferences(args, target)
get_preference(args, target)
set_preference(args, target)
```

Arguments are decoded Lua values with `mcp_reaper_json` null markers where the
schema uses JSON `null`. `target` is the exact MCP target table. Handlers return
a plain Lua table in `preference-contract.schema.json` shape. They must never
return the fake backend object, a native pointer, or a project handle.

A rejection for a known preference tool is `{status="rejected", error={code,
message}}` (set also carries `dispatched=false`). Unsupported raw argument
shapes may raise the existing bridge `check` error and are treated as a zero
effect by the runner only when the fake backend has recorded no call.

## Backend interface

Every method is invoked with `self` as the backend table unless called as a
method. The runner's fake implements exactly this interface.

```lua
backend.get_config_var_string(name) -> success:boolean, text:string
backend.set_config_var_string(name, value:string, persist:integer) -> integer
backend.sws_get_int_config_var(name, sentinel:integer) -> integer
backend.sws_set_int_config_var(name, value:integer) -> boolean
backend.sws_get_double_config_var(name, sentinel:number) -> number
backend.sws_set_double_config_var(name, value:number) -> boolean
backend.available -> {core_get:boolean, core_set:boolean, sws_int:boolean,
                      sws_double:boolean}
backend.version(name) -> string       -- provider/backend qualification version
backend.get_ini_file() -> string      -- active INI path, may be non-canonical
backend.profile_id -> string
backend.inventory_revision -> string
```

`set_config_var_string` returns the host code but must not be asked to translate
it. Mode `0` means runtime and mode `1` means persist; the production module
must pass exactly those values. Throwing from a setter means control crossed the
native boundary and the outcome is uncertain; throwing before this method is
called is a pre-dispatch failure.

The fake provides independent readback by storing text. Tests mutate its state
directly between calls to simulate another process, a project-scope mutation,
or a deliberately partial/nonmatching readback.

## Revision semantics expected by the runner

* A successful read returns an observation revision bound to instance, session,
  canonical INI identity, profile/inventory, registry revision, key, backend and
  the full native raw value (including unrelated bits).
* Repeating a read of the identical tuple returns the identical token.
* Any observed change in the tuple mints a new token, even if the decoded public
  value is unchanged. A later return to the old tuple does not restore the old
  token.
* Registry replacement, profile/provider change, session reload, or INI identity
  change invalidates outstanding read and write revisions.
* A `set_preference` write revision is valid only for the exact tuple just read;
  the comparison is performed again immediately before dispatch.

The runner asserts these semantics from public results only. It never reaches
inside the production module.
