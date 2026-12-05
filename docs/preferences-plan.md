# REAPER application preferences

REAPER exposes a native Lua API for reading configuration variables and changing a subset of application preferences. Implement an instance-scoped preference interface with per-key evidence for scope, type, application behavior and persistence. This is a proposal for a subsequent implementation. The [implementation packets and draft schemas](plans/runtime-preferences.md) specify the registry, guarded writer and qualification fixtures.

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
