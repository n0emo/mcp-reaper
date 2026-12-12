# REAPER responsiveness and gradual Rust migration

The first priority is returning control to the user on launch. The reported
delay is about ten seconds. Measure the bridge's contribution against bare
REAPER before attributing the delay to a particular call. Follow with scrolling,
playback and editing under idle and active MCP workloads.

## Release roadmap

Ship one small, independently reversible port per v0.2.x patch. The goal for
v0.3.0 is a native Rust extension that starts and serves ordinary MCP requests
with no Lua bridge loaded. Keep the existing server process and tool contracts.
Use REAPER's embedded Lua on demand only for features that require a Lua
execution context, such as user-supplied scripts. Document each remaining
exception and its lifetime. No persistent Lua wrapper is required.

The versions below are proposed milestones. Reorder the first ports if launch
traces point elsewhere. Split a port across more patches whenever necessary.
Compare each patch with both the previous release and the v0.2.2 baseline.

| Release | Smallest useful change | Evidence before release |
| --- | --- | --- |
| v0.2.3 | Add the paired launch probe, then replace one measured blocking startup call. First candidate is Windows process identity lookup in Rust. | Compare launch traces and child counts. Verify the same PID and creation identity, including failure and restart. |
| v0.2.4 | Move private startup directory preparation into the extension. Start with the jobs and artifacts directories on Windows. | No PowerShell wait for those directories. Test existing, fresh, shared and redirected paths and preserve access checks. |
| v0.2.5 | Port the corresponding POSIX directory preparation. | No shell launch for these checks. Verify permissions, symlink rejection and recovery on macOS and Linux. |
| v0.2.6 | Move one measured source of periodic stalls off the UI thread, starting with script recovery inventory. | Compare playback traces across multiple scan cycles. Verify cancellation, retention and recovery still complete. |
| Subsequent v0.2.x patches | Follow the sequence below, shipping one responsibility or small tool group at a time. | Show behavioral parity, bounded UI work and a tested rollback for each port. |
| v0.3.0 | Retire the persistent Lua entry point, scheduler and compatibility routing once the native path covers ordinary use. | Run the installed package with bridge Lua files unavailable. Verify startup, idle, reads, edits, jobs, render, shutdown and restart. Test scripting separately. |

### Sequence after startup

1. Port helper lifecycle, session ownership, heartbeat and request scheduling
   separately. Keep the existing transport while moving dispatch so failures
   can be isolated. Only one owner may publish or claim work per session.
2. Prove native dispatch with one read-only tool such as
   `get_project_details`. Compare results against the same fixed project state.
   Expand to small groups of track, item, MIDI and FX reads.
3. Port mutations one operation at a time. Test GUID targeting, revision
   conflicts, undo boundaries and error outcomes on separate disposable
   project copies. Never run both implementations of an edit on one project.
4. Move job coordination, capture and render orchestration in separate
   patches. Reuse existing Rust analysis and publication code. Preserve
   cancellation, durable state, ownership checks and rollback.
5. Move the remaining startup actions and diagnostics. Isolate explicit Lua
   execution behind an on-demand adapter. Check that normal use never loads
   it and that finishing a script leaves no background bridge loop.

### Rules for each patch

- Track each migrated operation, its owner, remaining Lua dependencies and
  coverage in the release checklist. Remove superseded code after parity is
  established. Keep the native extension boundary small and versioned.
- Select the implementation before accepting a request. During migration,
  route unsupported operations to the existing Lua implementation. Never
  fall back after a timeout, uncertain write or failed security check.
- Keep calls into REAPER on the main thread. Pass owned data to workers,
  contain Rust panics at the extension boundary and stop callbacks and workers
  before unloading. Test a delayed completion arriving after a bridge reload.
- Exercise both the native and compatibility paths against the same fixtures.
  Verify a matched package upgrade and downgrade with existing state. If a
  regression appears, revert the affected port and restart with a known-good
  package. Preserve pending jobs and inspect uncertain edits before retrying.
- Test the universal installer and manual installation instructions as the
  extension takes on new responsibilities. Before removing Lua-only startup,
  provide a tested upgrade path for users who installed only the scripts.

## 1. Capture the stall before optimizing

Start on Windows x64 with the installed v0.2.2 package. Use disposable profiles
and projects throughout. Compare the same host, audio configuration and project
in four configurations.

| Configuration | What the comparison isolates |
| --- | --- |
| Bare REAPER with the timing probe | Host, audio device and project startup |
| Extension installed, autostart disabled | Extension load and executable preparation |
| Autostart enabled, no MCP client | Lua startup, helper attachment and idle maintenance |
| Autostart enabled, client connected at launch | Discovery and early requests |

Use an external monotonic clock from process creation. Measure first visible
window, first acknowledged harmless UI action and the start of five consecutive
responsive UI probes. Send probes every 50 ms with at most one outstanding.
Require each acknowledgement within 75 ms. Record the longest interval without
a response during the first 30 seconds. A visible window alone can mask a stall.
Record bridge readiness separately via the first successful targeted read.
Keep failures and timeouts in the results. Exclude no startup samples.

Add opt-in timestamps around the Rust startup timer, executable preparation,
Lua entry, module loading, directory checks, process identity, helper launch
and attachment, first heartbeat, first recovery pass and first return to REAPER.
Count child processes and wall time in synchronous calls. Buffer measurements
in bounded memory and flush after the run. Check probe overhead with tracing off.

Alternate runs with the baseline. Separate first install, warm restart, cold
launch and recovery with a populated spool. Start with an empty project, then
repeat with a fixed large multitrack fixture. Record host load, storage, audio
buffer and OS. Use five pairs for diagnosis and at least twenty per primary
scenario for release comparisons. Report individual outliers, median, p95 and
maximum. Repeat on Apple Silicon and Linux, identifying WSL separately.

## 2. Remove blocking startup work

Investigate in this order, rerunning the paired launch test after each change.

1. In `crates/bootstrap/src/lib.rs`, the startup timer calls
   `prepare_executable()` even with autostart off. Separate required first-install
   materialization from routine startup. Preserve manual start and executable
   path actions. Measure permission checks and avoid redundant writes.
2. In `bridge/mcp_reaper_runtime.lua`, the store loads before the asynchronous
   helper exists. Its directory and identity checks can reach
   `windows.capture` and synchronous `ExecProcess` in
   `bridge/mcp_reaper_windows.lua`. POSIX setup also shells out. Time these
   calls first. A 30-second timeout is an upper bound, not a measured cost.
3. Use the existing Rust extension for a narrow asynchronous bootstrap API.
   Submit once, poll a readiness result cheaply, and perform private directory
   checks, process identity, executable verification and helper launch off the
   UI thread where possible. Keep REAPER API calls on the main thread.
   Returning to Lua between blocking subprocesses still stalls individual frames.
4. Make startup cancellable on reload and shutdown. Bind completion to the
   active generation. Keep requests gated until ownership and verification
   succeed. Report pending or failed state plainly. Bound retries, prevent
   duplicate launches and keep the manual Lua installation path working.
5. Prioritize current-session readiness. Defer unrelated retention, old-session
   inventory and optional modules. Finish any recovery required for safe
   admission before accepting affected operations. Measure first use as well.

## 3. Keep scrolling and playback responsive

Trace the full `poll()` callback in `bridge/mcp_reaper_bridge.lua`, including
queue scans, request dispatch, Lua allocation and garbage collection, helper
steps and maintenance. Correlate spikes with the 250 ms project sweep, 1 or 3 s
heartbeat, 5 s script recovery and 60 s retention passes. Run for at least three
minutes per workload to include repeated maintenance cycles.

- Measure idle with no client, connected idle, reads while scrolling during
  playback, eight jobs, waveform export, cancellation and recovery.
- Track UI acknowledgement delays, callback CPU and wall time, process CPU,
  filesystem activity, child launches, queue age and audio underruns where
  available. Check actual scrolling and audio on a physical host. Virtual
  displays and heartbeat probes alone cannot establish playback quality.
- Remove repeated idle work first. Track dirty state and requested work, use
  bounded incremental scans and cap outstanding completions. Preserve deadlines
  for liveness, cancellation and cleanup. Avoid waits inside undo and UI guards.
- Move expensive portable computation and I/O to Rust workers. Batch measured
  hot REAPER reads on the main thread, invalidate snapshots on project or
  revision changes and preserve edit ordering. Introduce new IPC only if traces
  still implicate transport. Never spin or block the UI waiting for a worker.

## 4. Proposed acceptance criteria

These are initial engineering targets, pending baseline measurements.

| Measure | Target |
| --- | --- |
| Added time to sustained UI responsiveness vs paired bare launch | Median ≤100 ms, p95 ≤250 ms |
| Additional main-thread stalls caused by startup | None over 50 ms, including after the window appears |
| Bridge readiness on a healthy warm launch | First targeted read within 1 s of UI readiness |
| Idle bridge callback wall time | p95 ≤1 ms, p99 ≤2 ms |
| Cooperative bridge work during playback | Aim for ≤2 ms per turn, investigate every turn over 5 ms |
| Playback and scrolling | No added underruns on a clean baseline, no recurring UI pauses, report UI latency deltas |

Keep the existing [RT-04 thresholds](runtime-isolation-timing.md) unchanged.
Add a Rust xtask for paired launch measurement and machine-readable results.
Use deterministic checks in CI for startup ordering, disabled autostart,
helper delays or failure, stale completions, unsafe paths and bounded work.
Use controlled native hosts for timing qualification. Exercise
`scripts/test-reaperpkg-native.py`, `scripts/test-runtime-async.py`,
`scripts/test-runtime-isolation.py` and `scripts/test-workflows.py` alongside
the new checks. Verify cold launch, immediate quit, restart, first command,
render rollback and cleanup before shipping. Keep Python confined to tests.

Deliver the measurement harness and baseline first, then startup fixes, then
steady-state improvements. Include before-and-after traces with each change
and keep each optimization independently reversible.
