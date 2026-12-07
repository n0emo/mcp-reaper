# Production report and Linux reproduction

The supplied report concerns mcp-reaper 0.1.5 with REAPER 7.86 on macOS ARM64.
Linux validation is separate from reproducing that original installation.

## Reported defects

1. `start_render` rejects `$region` and other native wildcard output patterns.
2. `describe_api("Main_SaveProjectEx")` returns runtime availability without
   documented signatures, parameters or returns.
3. Blocking native calls through `execute_lua` exceed the default 3-second
   transport wait, although their effects may subsequently complete.
4. `list_instances` exposes unavailable historical instances; the original
   first discovery call took approximately 12 seconds.

## Supplied project fixture

The user supplied `salvation-breakers-reaper-projects.zip`. It contains eight
projects, their media, and nine custom JSFX. The SFX project contains 107 regions
and uses `RENDER_PATTERN $region` with project-region bounds.

Static inspection found no missing relative media files or absolute media
references in any of the eight projects. This is not a native playback, plugin
loading, audio-quality or render verification.

All eight projects retain absolute macOS render destinations. Native Linux
reproduction must use disposable copies, redirect every render destination, and
install the bundled JSFX only into the disposable REAPER resource directory.
The original ZIP and extracted reference projects must remain unchanged.

## Validation boundaries

Offline tests, native Linux x86_64 tests, Linux ARM64 tests, and the original
macOS observation are distinct evidence. Missing prerequisites and untested
architectures must remain explicit rather than counted as passing checks.
Do not treat arbitrary installed APIs, third-party providers, physical audio
devices, or manual UI interactions as verified by a passing fixture suite.

## Temporary storage

The validation host has a small `/tmp` tmpfs independent of its disk-backed
home filesystem. A full tmpfs can produce `No space left on device` inside a
Lua callback even when the home filesystem has ample capacity.

Use a private, writable disk-backed directory for test scratch:

```sh
mkdir -p /path/on/disk/mcp-reaper-tests
chmod 700 /path/on/disk/mcp-reaper-tests
TMPDIR=/path/on/disk/mcp-reaper-tests python3 scripts/test-offline.py
```

Keep Cargo output on disk as well (the repository's default `target/` is
sufficient). A disk-backed `TMPDIR` does not relocate an already running
bridge's spool; select a private disposable bridge directory when launching
the test host. Never move an active bridge spool or delete another instance's
state to recover space.

## Fix references

- [Multi-output rendering](render-multi-output.md): native wildcard patterns,
  bounded output planning, no-overwrite publication, and per-file artifacts.
- [API metadata sources](api-metadata.md): matching Linux build strings, the
  generated REAPER 7.86 fallback catalog, and documented native flag bitmasks.
- [Transport waits and instance discovery](transport-and-instances.md):
  per-call `execute_lua.timeout_ms`, explicit unknown execution outcomes,
  `list_instances.include_stale`, and bounded startup maintenance probes.

## Supplied-project native result

On Linux x86_64 with REAPER 7.86, all eight supplied projects opened with no
missing audio takes. The SFX project rendered all 107 regions through
`start_render` in 10.6 seconds. The completed job reported 107 distinct artifacts;
all file sizes, SHA-256 digests, decoded WAVs and region durations matched.
Settings reported all 107 targets without truncation. No hidden staging
directory remained.

This verifies the supplied-project rendering workflow, not every Linux runtime
or performance requirement. See [native Linux validation](linux-native-validation.md)
for the build identity, evidence and separately tracked isolation/performance
checks.
