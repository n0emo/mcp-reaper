# REAPER application preferences

REAPER exposes a native Lua API for reading configuration variables and changing a subset of application preferences. Version 1 implements an instance-scoped preference interface with per-key evidence for scope, type, application behavior and persistence. The [implementation packets and draft schemas](plans/runtime-preferences.md) specify the registry, guarded writer and qualification fixtures; the version-1 production registry remains empty until independent native evidence exists.

## What the host supports

| Interface | Behavior and consequence |
| --- | --- |
| `reaper.get_config_var_string(name)` | Returns a success flag and text. Some keys read current memory and others read the INI file. Preserve the success flag, including when a valid value is empty. A successful read alone establishes neither global scope nor writability. |
| `reaper.set_config_var_string(name, value, persist)` | Converts from text to the host's type. Return codes identify failure (0), global preference (1) or project setting (2). Mode 0 requests an in-memory update. Mode 1 also writes a matching global preference to the INI. Mode 2 covers project defaults. Mode 3 supports certain file-backed keys and has special deletion semantics. The initial global writer would expose modes 0 and 1 only for qualified keys. |
| `reaper.get_ini_file()` | Locates the active instance's configuration file, including installations started with a separate profile. Use the actual path for profile identity and isolated acceptance tests. |
| SWS `SNM_Get/SetIntConfigVar` and `SNM_Get/SetDoubleConfigVar` | Optional typed accessors. SWS looks in project preferences first. Enable a fallback only for a tested global-only key on the installed provider version. The getters accept a failure sentinel. The setters have success flags, and persistent behavior requires separate qualification. |

The core setter can update memory before reporting which scope it found. Classify keys before dispatch. A trial write followed by inspection of its return code could already have changed a project setting. REAPER also distinguishes a stored value from the moment an audio engine, device, editor or window consumes it. [Core getter](https://www.reaper.fm/sdk/reascript/reascripthelp.html#get_config_var_string) · [Core setter and persistence modes](https://www.reaper.fm/sdk/reascript/reascripthelp.html#set_config_var_string) · [Active INI location](https://www.reaper.fm/sdk/reascript/reascripthelp.html#get_ini_file) · [SWS API registration](https://github.com/reaper-oss/sws/blob/master/ReaScript.cpp)

A read-only check on 2026-12-05 used stock REAPER 7.86 on Linux x86_64 with a temporary `-cfgfile` profile. Both core config functions were present, `get_ini_file()` identified the temporary profile, and reading `undomaxmem` returned success with `"256"`. A fabricated key returned false with an empty string. The profile lacked the SWS integer accessor. Write behavior, units and restart persistence of this example key still require qualification.

## Proposed tool contract

| Tool | Inputs | Result |
| --- | --- | --- |
| `list_preferences` | Instance target, optional query, offset, limit | Paginated registry entries for the detected host and provider versions. Each entry describes its stable key, type, constraints, supported write modes, read source and application timing. |
| `get_preference` | Instance target, registered key | Typed value, exact host text, provider, read source, observation revision and supported modes. An unavailable or unrecognized key produces a distinct diagnostic. |
| `set_preference` | Instance target, key, typed value, `expected_revision`, mode `runtime` or `persist` | Previous value, requested value, observed value, host result, resulting revision and application status. Return enough information to determine whether a later read or restart verification is needed. |

A caller selects an instance through the existing instance registry. Reject `target.project_id` for these tools and avoid selecting any project tab. Keep the revision local to an instance, session, profile, registry version, key and its observed value. Immediately before a write, re-read the key and compare revisions. This detects a stale observation when the value has changed. External writers and other host processes remain outside this check's atomicity guarantee. For undoing a successful change, read again and issue a new guarded write with the previous typed value.

An initial registry entry holds the native variable name, verified global scope, application label, wire type, accepted range or enum, canonical conversion, affected bit mask where applicable, required API or extension version, and qualified OS/build profiles. Preserve unrelated bits in a shared integer setting. Return explicit `unknown` for unmeasured restart or activation behavior. An installed export establishes capability at the function level. Per-key tests establish eligibility for the typed writer.

Start with a small set of reversible, qualified application preferences. Leave unknown keys out of the writable registry. File-only settings, settings stored in separate device or extension files, and project defaults require separate evidence and designs. For a runtime request, report that persistence was not requested. REAPER may save settings later as part of normal shutdown. For a persistence request, report the host's acknowledgment separately from durable readback and effective runtime behavior. If a setter succeeded but verification failed, report the observed partial outcome and require a fresh read before retrying.

## Qualification

1. Start a disposable profile for the target OS and REAPER build. Record the active INI path from the host, available core functions and SWS version. Use two disposable projects to check for project-local changes or collisions. Keep the operator's regular profile outside the test.
2. With the Preferences UI or another independent observation, establish the label, encoding, allowed values and scope of each candidate. Verify the baseline with the getter and capture the relevant profile state. Exercise boundary and failure values on disposable data only.
3. For each write mode, change one setting, read it back, verify the intended program behavior and check both projects. Observe whether reopening the relevant window, restarting a subsystem or restarting REAPER is necessary. A getter that reads the INI can agree immediately while the running subsystem continues using old settings.
4. Close REAPER normally, relaunch the same profile, and verify persisted and effective values. Restore the original value and repeat verification. Cover missing providers, unsupported keys, stale revisions, same-value writes and failed post-write readback. Record evidence per OS, build, provider, key and mode.
5. Add a registry entry after the applicable checks pass. Use the native API for live writes. Concurrent instances can share configuration files, and REAPER can save its current settings on shutdown, overwriting an out-of-process edit. Any future offline profile editor would need a closed profile, file-format preservation and independent recovery tests.

## Implementation status

`bridge/mcp_reaper_preferences.lua` implements `list_preferences`, `get_preference` and `set_preference` for one explicitly addressed instance. It never accepts `target.project_id`, a native variable name, a provider choice or a project pointer. `bridge/mcp_reaper_preference_registry.lua` is the reviewed production registry and currently contains no entries. The materialized MCP records are in `schemas/preference-tools.json`.

| Packet | Implemented surface | Qualification state |
| --- | --- | --- |
| PREF-01 | Registry validation, deterministic sorted pagination, typed read codecs, canonical INI identity, observation revisions and exact 64-bit bit words. | Empty success on every host. No key is promoted without a real profile record. |
| PREF-02 | Revision-guarded runtime/persist writes, full-word preservation for bit fields, dispatch authentication, post-write readback, uncertainty, quarantine and honest persistence/activation fields. | Offline/fake-adapter conformance only; no native write pass. The shipped writable registry remains empty. |
| PREF-03 | Gated qualification pipeline for read, runtime and persist, including reviewed candidate/evidence/identity checks, independent effect, restore, normal quit and preserved-profile restart. | Native mode remains **blocked** because the reviewed candidate list is empty, so no host starts and no setter is called. The pipeline is implemented and host-free tested; no actual native qualification pass exists. |

The runtime registers the handlers directly in `bridge/mcp_reaper_runtime.lua::handlers`, before any project selection or `with_target` resolution. The write path is not part of grouped or single project edit requests: `src/tools.rs::prepare_edit_step` excludes it and `bridge/mcp_reaper_edit_requests.lua` has no preference entry. Project undo and project revisions are never used as preference guards.

The module exposes one constructor, `new(environment)`, and the returned instance exposes only the three handlers. Production passes its registry and a host callback and omits the backend so the native adapter is used. The deterministic test constructor is documented in `tests/fixtures/preferences/INJECTION-API.md`; it injects a test-only backend and is never reachable from an MCP tool. No constructor, handler or schema accepts an arbitrary native setter name.

### Read and registry rules

* Only a strict `target:{instance_id}` that matches the receiving host is accepted. Reads and previews do not select a project tab.
* The registry is validated before selection. Duplicate keys, conflicting aliases, overlapping or non-single-bit masks, incompatible read sources, duplicate enum host texts, identical boolean texts, malformed evidence IDs and more than 256 entries fail closed.
* Stable keys are sorted bytewise. Query matching folds ASCII `A-Z` only; other UTF-8 is matched exactly. Offset defaults to 0, limit to 32 with a 64 maximum, `total` is post-filter and pages are bound to the first page's query and registry revision. A later page that omits `limit` reuses the first page's limit.
* The registry revision is opaque, profile/session-bound and changes with the selected registry, profile, inventory revision, canonical/raw INI identity or session. A registry or provider change invalidates old page and write revisions.
* Known, unavailable and unknown keys are distinct (`provider_unavailable`, `profile_mismatch`, `unknown_key`). The read-only packet performs no setter calls.
* A core getter's `false` result is `read_failed` even when its text is empty. `true,""` is accepted only when the registered codec permits an empty value. SWS typed reads require a matching exact provider family version, a declared global-only probe, and a failure sentinel outside the full qualified range or bit width/sign native domain. A width-64 SWS `bit_flag` has no representable sentinel outside the full 64-bit domain and is rejected.
* Integer text is canonical signed decimal. Number text is finite, locale-independent and rejects negative zero. Strings are NUL-free well-formed UTF-8 bounded in bytes. Enum and boolean text comparisons are exact.
* `bit_flag` observations expose the full unsigned width-specific magnitude as `raw_integer`. The implementation uses 64-bit integer bits with 32-bit-limb parsing/formatting for unsigned 64-bit words, validates a single nonzero mask below the width, and preserves every unrelated bit.

### Observation and write rules

* An observation token covers instance, session, profile, inventory revision, registry revision, canonical and raw INI identities, key, backend and the exact native text/word or typed value. Repeating the same tuple keeps the token; any tuple change or A→B→A mints a new token.
* Immediately before dispatch the handler re-reads the native value and compares `expected_revision`. A stale, missing or cross-key revision is rejected before any setter call.
* Only core modes 0 (runtime) and 1 (persist) are dispatched. Mode 2/3, project defaults, device files and file-only settings are never attempted.
* Runtime same-value writes return `unchanged` without dispatch. A persist same-value request still dispatches because durable storage was explicitly requested.
* Only core return code 1 acknowledges a global update. Return code 2 is `scope_mismatch` and quarantines the key for the live session. Code 0, undocumented codes and setter exceptions are uncertain. No second backend is tried after dispatch.
* A successful result (`applied`) requires a matching post-write readback in addition to the acknowledgment. Bit writes additionally require exact equality of all unrelated bits. Failed reads return `readback_failed`; differing values or bits return `readback_mismatch`. For a signed sub-64 SWS bit flag, the setter receives the signed canonical native integer while the public `raw_integer` stays the unsigned width-specific magnitude.
* After any uncertain dispatch the old guard is invalidated even if a fresh getter repeats the previous raw value. Recovery is a fresh read followed by a new guarded write using the previous typed value.
* `persistence` is `not_requested` for runtime and `acknowledged` only for a qualifying core persist acknowledgment. `activation` comes from the per-mode qualification record. `effective_state` stays `unknown` until an independent effective-value check actually runs.

### Qualification outcome

The host-free conformance and qualification regression suites exercise the production constructor and the actual gated pipeline with a fake launcher/backend/effect adapter. They do not promote a key, select a shipped registry entry, start a real host or call a real setter.

The baseline gate requires the live read's typed value to match the reviewed evidence baseline before any read is considered eligible or any setter is called. Declared baseline raw text and raw integer values must also match. If they do not, the read/runtime/persist records fail or block with zero setter calls. A qualifying run restores the **captured pretest live baseline**, not a synthesized or evidence-only value.

`scripts/test-preferences.py --qualify` is the only promotion path. Its current recorded outcome is:

* The reviewed candidate list is empty. The command exits **2** with `status:"blocked"`, `reason:"no reviewed native candidate is available"`; the launcher is available but **no host was started and no setter was called**. The shipped writable registry is unchanged. This is a missing reviewed-candidate prerequisite, not a missing implementation.
* The implemented qualification pipeline validates the reviewed candidate fields, repository-relative evidence references (`path`, byte count and SHA-256), evidence JSON procedure and dated observations, exact live profile/inventory/provider identity and INI digest, with measured build/platform/Lua/bridge data retained in the record. It supports separate read, runtime and persist records.
* For runtime and persist it is not a preflight-only block. A complete reviewed candidate would run guarded writes, invalid/bounds cases, independent before/after effect observation, post-write readback and restore through the same disposable session. Runtime records require the write/effect/restore checks; persist additionally requires normal REAPER quit, restart of the **same preserved profile**, persisted readback, effective behavior after restart, restore to baseline, a second normal quit/restart and restored baseline verification.
* An ambiguous write is `blocked` and is never retried or automatically restored. A wrong effect, missing post-write readback, failed restore, abnormal restart or a candidate-to-live profile/provider/inventory/INI mismatch prevents qualification; measured build/platform/Lua/bridge data is retained in the record.
* Read-only qualification may leave write/effect/restart checks `not_applicable`; required read checks must still be exactly `pass`. No `failed`, `blocked` or `untested` record is eligible.
* Because the reviewed candidate list is empty and no actual native run has passed, no eligible writer exists and the production registry remains `entries: []`. A passing host-free pipeline is not a native qualification claim.

`bridge/mcp_reaper_preferences.lua` exposes `validate_qualification` for the same conservative rule set. Promotion still requires a reviewed registry edit and matching evidence digests. `schemas/preference-tools.json` is a generic value-shape contract and contains no qualified key, native name or promoted value. Until a native record passes for `(key,native name,type,scope,mode,profile,provider version,inventory revision)`, the production registry remains `entries: []`, as shipped in `bridge/mcp_reaper_preference_registry.lua`; no real PREF-03 key is claimed or enabled.
