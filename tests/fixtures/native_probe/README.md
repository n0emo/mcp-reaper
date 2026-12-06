# WF-02 native boundary probe

This directory contains only the disposable native fixture for
`scripts/test-native-boundary.py`.  The runner never installs into the primary
REAPER resource path.

## Pinned inputs

`pins.json` pins both inputs by commit and by the exact header bytes used for
the ABI:

- `justinfrankel/reaper-sdk` commit `61cc0d4ada1e4d8438186ed8ba5e5f9d72b148b9`
  (`sdk/reaper_plugin.h`, `sdk/reaper_plugin_functions.h`)
- `justinfrankel/WDL` commit `7e9c721bfc2a0bd0a439f9dac60bdd2c66612b41`
  (`WDL/swell/swell.h`)

`--sdk` may point at the SDK repository root or at its `sdk/` directory.  WDL is
found beside that checkout, below it, or through `REAPER_WDL`.  The runner
creates a temporary include layout, because an unmodified SDK header includes
`../WDL/swell/swell.h`.

## Fixture

`boundary_probe.cpp` is one extension used by both cases.  It provides:

- `Audio_RegHardwareHook` / `audio_hook_register_t.OnAudioBuffer` with
  preallocated lock-free atomics only in the audio callback.  The callback does
  no logging, I/O, allocation, locks, REAPER API calls, IPC or Lua.
- passive `hookcommand2` filtered to one fixture action.  It increments counters
  and returns `false`, so normal dispatch continues.

The extension exposes `reaper.MCPBoundarySnapshot()` and
`reaper.MCPBoundaryControl(operation)` for measurements on the main thread.
It writes `load.json`, an on-demand `snapshot.json`, and `unload.json` under
`MCP_BOUNDARY_PROBE_DIR`; none of those writes happen in the audio callback.
Explicit counters cover audio register/deregister and hook
register/unregister, and the snapshot records main, pre, post and hook thread
identities.

`fixture.rpp` is the empty disposable project copied into the temporary
resource directory.

## Runner

```sh
python3 scripts/test-native-boundary.py --self-test
python3 scripts/test-native-boundary.py \
  --sdk /path/to/reaper-sdk \
  --reaper /Applications/REAPER.app \
  --case WF.SDK.01 \
  --evidence-dir /path/to/evidence
python3 scripts/test-native-boundary.py \
  --sdk /path/to/reaper-sdk \
  --reaper /Applications/REAPER.app \
  --case WF.SDK.02 \
  --evidence-dir /path/to/evidence
```

Exit codes are deliberately distinct:

The runner uses the repository's retained Lua/provider inventory through the
built MCP server.  It looks for `target/release/mcp-reaper` or the path in
`MCP_REAPER_BINARY`; a missing server is an exit `2` prerequisite, not an
absence claim.  Boundary-record evidence paths are relative to the
`--evidence-dir` bundle root and are prefixed with the case directory.

- `0`: the case passed its native oracle and cleanup, inventory search and
  unload were verified.
- `1`: the fixture ran but the probe, unload or cleanup failed.
- `2`: a prerequisite was missing: SDK/WDL pin, compiler, native target,
  REAPER, built MCP server, open audio device, physical key/MIDI observation or
  a complete inventory search.

`WF.SDK.02` is not passed by a generated action.  The runner does not invoke
`Main_OnCommand` for this case, because some REAPER builds enter `hookcommand2`
for that path too.  Without a physical key/MIDI event the case remains
inconclusive.  An operator can bind the disposable action
`MCP native boundary passive hook fixture` to a spare key or MIDI control and
set `MCP_REAPER_BOUNDARY_PHYSICAL_SECONDS=30`; the runner then opens an explicit
observation window for the printed command.  Likewise, absence of a Lua route is
claimed only when the positive-control inventory search
(`GetAudioDeviceInfo`) succeeded.  Offline accessor samples are not treated as
audio-thread callback evidence.

## Local attempt

On 2026-12-05 (macOS 15.7.7 arm64, REAPER 7.86/macOS-arm64) the pinned fixture
built and loaded in a disposable profile.  The live inventory search found 797
Lua APIs, 81,037 actions and 5 providers; `reaper.APIExists("GetAudioDeviceInfo")`
was true while `Audio_RegHardwareHook`, `OnAudioBuffer` and `hookcommand2` were
not callable Lua symbols.  The audio case then returned exit `2`
(`audio_device` missing) with cleanup confirmed, because
`GetAudioDeviceInfo("MODE")` reported no open device in that disposable profile.
The hook case registered `hookcommand2`, exposed it as a filtered passive hook and
deregistered it, but no physical key/MIDI event was available, so it remained
inconclusive.  A probe of this host also showed that a generated
`Main_OnCommand` invocation can enter `hookcommand2`; that path is therefore not
used as any kind of control.  Subsequent host launches were intermittently
blocked before the startup script under heavy concurrent CI load; those attempts
are not counted as native evidence.
