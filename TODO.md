# Roadmap to full REAPER Lua coverage

## Next release · v0.2.1

- [x] Ship `mcp-reaper-v0.2.1.ReaperPkg`: one universal native package with
  automatic executable/worker installation and bridge startup, leaving only
  AI-agent MCP configuration to the user; no ReaPack dependency.
- [x] Add **MCP REAPER: Show executable path**, with copyable absolute path and
  MCP configuration for the active profile, including portable/custom directories.

The [v0.2.1 implementation plan](docs/plans/v0.2.1-reaperpkg.md) covers native
platform selection, automatic bootstrap, package ownership and release acceptance.

## Coverage roadmap

The original tools are `get_project_name`, `inspect_tracks`, `create_midi_item`, and `create_midi_notes`.
Version 0.1.1 adds take discovery, timing conversion, paginated event inspection, revision-guarded event editing,
and packed MIDI reads/replacement. See the [MIDI schemas](schemas/midi-tools.json) and
[editing reference](docs/midi-tools.md) for the implemented surface and its bounds.
Version 0.1.2 adds revision-guarded track management, folders, mix/recording settings, native scalar/string properties,
routing and groups, track FX chains and containers, parameters, presets, named configuration, pin maps, envelopes and
automation items. The [track schemas](schemas/track-tools.json) and [track reference](docs/track-tools.md) describe their
contracts and coverage boundaries. `execute_lua` also runs trusted local ReaScript source synchronously with structured
arguments, results and error outcomes; see [Lua execution](docs/lua-execution.md). These routes do not establish verified
complete coverage of the installed Lua API.
Version 0.1.3 adds explicit instance/project targets, session-scoped resource handles, a versioned lossless Lua value
format and journaled cooperative jobs. Dedicated tools cover project/tab lifecycle, timeline editing, items and audio
takes, take FX, transport, render settings, background rendering, bounded sample analysis and native UI actions.
See [runtime and project contracts](docs/v013-tools.md), [media workflows](docs/workflow-tools.md) and their native suites.
These additions cover the documented workflows; they do not establish exhaustive coverage of every installed API,
extension, UI context or plug-in. Targeted APIs and operating systems still need their own qualification evidence.
Version 0.1.4 adds searchable installed API/action/extension catalogs, installed-help signature parsing and generated
`describe_api`/`call_api` descriptors using the lossless value format. Managed native ReaScripts have independent Lua
states and registered action identities, with deferred callbacks, exit handlers, graphics and lifecycle journals.
Application preference tools are implemented as a fail-closed empty registry with read and guarded-write contracts.
See [preference tools](docs/preference-tools.md) and the [instance-scoped preference plan](docs/preferences-plan.md);
no key is native-qualified.
See [discovery and native script contracts](docs/v014-tools.md). These are general execution routes; each API and
extension still needs its own qualification evidence.
Version 0.1.5 adds persistent installation inventories, declarative module manifests, schema units, provider adapters,
section-aware action dispatch and recoverable edit requests. The release workflow collects inventories and native test
logs from its Linux jobs. See the [0.1.5 tool contracts](docs/v015-tools.md).
The long-term goal is to let an MCP client do anything a local Lua ReaScript can do in the same REAPER installation and
execution context. The milestones below track implemented foundations and remaining work.
Start a remaining milestone from its [implementation packet, proposed schemas and acceptance tests](docs/plans/implementation-handoff.md).

### Current implementation summary

The current unreleased work adds two offline-validated surfaces alongside the published 0.1.5 tools:

- **Immutable artifacts.** A private spool and typed range-read tools expose bounded render, packed-MIDI and pre-FX
  waveform snapshots. Exports are managed jobs; `get_job` publishes a committed artifact only after matching terminal
  evidence and otherwise reports `artifact_error`. Payloads are capped at 256 MiB, range reads at 65,536 bytes, leases
  at 5 minutes and 24 hours after publication. The Rust store and analysis worker have native Windows filesystem and
  locking backends alongside POSIX. Windows maintenance pins non-empty non-artifact metadata when the subsystem-specific
  cleanup proof is not implemented. Native Windows workflow qualification remains open. See the
  [artifact tool guide](docs/artifact-tools.md), [public schemas](schemas/artifact-tools.json) and
  [lifecycle plan](docs/plans/artifacts-workflows.md).
- **Application preferences.** Instance-only read/list and guarded runtime/persist write contracts are implemented with
  strict registry validation, typed codecs, exact bit words and session/profile-bound observation revisions. The shipped
  writable registry is **empty**: every key reports `unknown_key`, and no native preference is qualified. A write is
  `applied` only after host acknowledgment and independent readback; ambiguous outcomes are `uncertain`. See the
  [preference tool guide](docs/preference-tools.md), [public schemas](schemas/preference-tools.json) and the
  [qualification plan](docs/preferences-plan.md).

These are implemented offline and fixture-tested foundations. They do not close any remaining roadmap checkbox or
qualify a native provider, hardware path, UI interaction, installer, signature or manual observation, and they do not
establish complete coverage of the installed API. The unchecked milestones, native evidence and platform matrix below
remain the gates; passing an offline schema or fake-backend suite is not a native qualification claim.

## What counts as complete?

Measure coverage against a recorded installation: REAPER build, OS, CPU, Lua version, bridge version, installed extensions
and their versions when available. Keep separate results for each profile. New REAPER releases, plug-ins, scripts and custom
actions change the inventory.

| Measure | Acceptance criterion |
| --- | --- |
| Discovery | Every Lua-callable entry in the local reference, every additional enumerated runtime export, and every enumerated action in each supported section has a catalog record. Document the source and gaps for opaque modules. |
| Reachability | Every in-scope entry has a working route through a domain tool, generated invocation, section-specific action, or trusted script. Record required contexts, resources and side effects. |
| Verification | For each entry, retain a fixture or a manual procedure with an observed result on the named installation. Track untested, blocked, and failed entries separately. |
| Composition | Compare representative standalone ReaScripts with equivalent bridge jobs, including multi-return calls, callbacks, UI, binary data and cleanup. |

Publish raw counts and test dates. A **100% verified** label requires a checked inventory, complete reachability, and passing
evidence for every entry and required context in that profile. Count missing prerequisites explicitly. A successful arbitrary
script demonstrates generality; it supplies no evidence about untested APIs. Custom user code has infinitely many possible
programs, so composition uses representative scenarios and states which ones ran.

[REAPER's guide to generating documentation for the installed host](https://www.reaper.fm/sdk/reascript/reascript.php#documentation) · [ReaScript API reference](https://www.reaper.fm/sdk/reascript/reascripthelp.html)

## 1. Discover the installed API and actions

- [x] Import matching local ReaScript help with build, source and digest evidence. Parse ordered Lua parameters and
  return values, optional parameters and variadics when the declaration is unambiguous. Refresh reports catalog diffs.
- [x] Combine help declarations with live `reaper`, `gfx` and REAPER array exports. Distinguish runtime-only exports,
  documented-but-unavailable entries and declarations lacking usable descriptors.
- [x] Detect common extension providers with runtime exports and version evidence when available. Search installed
  extension evidence without loading arbitrary libraries.
- [x] Enumerate actions by installed section, including custom actions and registered scripts, with numeric and named
  command identities, displayed names and section context.
- [x] Search and paginate API, action and extension catalogs, guarding subsequent pages with an opaque catalog revision.
- [x] Persist immutable catalog snapshots with build, platform, architecture, Lua and bridge versions. Compare retained
  revisions by identity and inspect both declarations when signatures or deprecation details change. Package generated
  inventory artifacts and native test logs through release CI. [Inventory artifact schema](schemas/api-inventory-artifact.json)
- [x] Import caller-supplied module declarations, examples and deprecation notes. Search by object, operation, context and
  availability. Profiles distinguish runtime probes, installed files and manifest declarations. [Module manifest schema](schemas/module-manifest.json)
- [ ] Collect named native qualification profiles for additional extension versions, REAPER builds and operating systems.
  Record independent readback for each provider workflow that the profile claims to verify.

**Exit test.** Compare an installation with stock REAPER to one with extensions and custom actions. Installing or removing a
provider produces a catalog diff and changes the reported availability.

On 2026-12-05, the stock macOS ARM64 REAPER 7.86 profile exposed 795 Lua API entries and 81,019 action records across
its sections. A profile with SWS 2.14.0.7, ReaImGui 0.10.0.5 and js_ReaScriptAPI 1.310 exposed 2,228 API entries
and 125,432 action records. The suite passed the stock/extension comparison, custom action discovery, manifest and
signature comparisons, MCP reconnect and bridge-session reload. The original macOS profile stalled before launching
scripts on a full REAPER restart. A cross-build result requires running the comparison against a second REAPER build.
The [discovery suite](scripts/test-discovery.py) records baseline revision IDs alongside its fixture runs.

[SWS](https://www.sws-extension.org/) · [js_ReaScriptAPI](https://github.com/juliansader/ReaExtensions) · [ReaImGui package and documentation](https://github.com/ReaTeam/Extensions/blob/master/API/reaper_imgui.ext)

## 2. Establish durable identities and lossless values

- [x] Give each running bridge a session ID. Let clients select a REAPER instance and project tab explicitly. Return project
  identity and revision with reads, and offer an expected-revision check before edits.
- [x] Resolve track, item, take and FX GUIDs within their owning project. Numeric list positions change after reordering.
  Keep project identity independent of its path so unsaved and duplicated tabs can be distinguished.
- [x] Keep Lua userdata, native pointers, functions, coroutines and opaque extension objects inside their owning REAPER
  process. Return typed handles scoped to session, project and owner. Validate on use with `ValidatePtr2` where applicable or
  a provider-specific check.
- [x] Track owned and borrowed handles. Run each required destructor once, expire invalid handles on deletion, tab closure
  and restart, and release job-owned resources on cancellation. Exercise undo/redo and object recreation.
- [x] Define a versioned wire format for nil slots in ordered return values, binary strings, 64-bit integers, arrays, maps
  and non-finite numbers. Use explicit tags or handles wherever plain JSON loses information. Cover cyclic structures and
  functions through references.
- [x] Publish `x-unit` on domain quantities, including project seconds, quarter notes, take PPQ ticks, sample frames,
  channel counts, one-based MIDI channels, normalized parameters and linear gain. Gain descriptions give the dB
  equivalent. Dynamic fields identify the controlling native property, unit selector or plug-in. Project time conversion
  uses the target tempo map and effective sample rate. Take PPQ conversion uses REAPER's take-aware functions.

**Exit test.** Retain a handle across a reorder, then delete its object or restart REAPER. Confirm the old handle fails
without ever addressing the replacement object. Round-trip a binary string with NULs and a return tuple containing a middle
nil.

Handles survive client reconnects to the same live bridge generation. A bridge restart expires them. Native identity
checks use observed lifetime, pointer and GUID evidence; unobserved delete/recreate operations that reuse all evidence
cannot be distinguished. Opaque extension resources require an appropriate caller-supplied validator and destructor.

[REAPER object validation](https://www.reaper.fm/sdk/reascript/reascripthelp.html#ValidatePtr2) · [Lua values and types](https://www.lua.org/manual/5.4/manual.html#2.1)

## 3. Expose functions and actions without flooding tool discovery

- [x] Generate argument and result descriptors from installed help. `describe_api` and `call_api` cover ordinary calls,
  ordered returns and session handles; REAPER arrays have a receiver adapter. Reject bridge lifecycle callbacks through
  this route and use native scripts for a separate action context.
- [x] Manage stock audio accessors and SWS fast strings through owned handles. Validate sample array capacity and bound
  fast-string reads and writes. Provide a managed native ReaImGui size-constraint callback with an invocation check
  and detach on cleanup. The native suite reports which installed providers exercised these paths.
- [x] Publish representative underlying APIs in each musical task's `x-reaper-apis`. The domain schemas identify
  target objects, expected revisions, quantities and results. The [composition example](docs/v015-tools.md#compose-a-domain-edit-through-lua)
  sets the same track gain through a domain edit, trusted Lua and a generated invocation.
- [x] Query installed action sections by section-local or named command. Dispatch Main actions, MIDI editor and event-list
  actions in the matching editor, and docked Media Explorer actions through js_ReaScriptAPI. State reports toggle feedback,
  dispatch route and context availability. Known file dialogs and the custom-action continuation prompt carry explicit
  interaction classifications. Other actions report unknown interaction requirements.
- [x] Journal caller-supplied edit request IDs on a specified instance. The bridge executes supported edits on REAPER's
  main thread, checks optional revisions and returns the recorded outcome for a matching retry. A replacement host can
  read the original instance's journal. A dispatch with an unconfirmed outcome remains unknown.
- [x] Group supported same-project edits under one undo label. A failed group checks the identity of its undo entry
  before rolling it back. Results expose per-step outcomes, rollback status and possible external effects, including file
  writes, transport or background work. [Edit request schemas](schemas/v015-tools.json)
- [ ] Extend provider adapters and retain native ownership, buffer and callback evidence for additional provider
  versions and platforms. Section-specific dispatch still requires a verified native route for inline MIDI, Crossfade,
  alternate Main sections and other installed sections. Floating Media Explorer windows require a reliable owner check.

**Exit test.** A client discovers a previously unwrapped function from local help, resolves the required object, calls it,
and independently verifies its result. Repeat for an installed extension and a non-main action section.

On 2026-12-05, the 0.1.5 native suite passed on stock REAPER 7.86 for macOS ARM64. It read back samples through owned
audio accessors, checked handle expiry after deletion, dispatched a MIDI editor action against the expected take and
rejected a different take. A grouped track and MIDI-item edit produced one undo entry. The suite also exercised failed
group rollback, an MCP timeout with a matching retry and edit-journal recovery after bridge reload.
On the same host, a separate profile passed the SWS 2.14.0.7 fast-string allocation, mutation, readback, destruction and
expired-handle checks. ReaImGui 0.10.0.5 invoked the EEL size callback and detached it. With js_ReaScriptAPI 1.310,
the suite dispatched command 42026 in docked Media Explorer section 32063 and observed its toggle state change.

## 4. Run trusted Lua programs and long-lived jobs

- [x] Offer `execute_lua` to trusted local MCP clients with the full authority of a ReaScript, alongside the typed tools.
  Document project, filesystem, process and UI access. Execution uses the same private spool as domain tools.
- [x] Accept trusted source and typed values through synchronous execution and jobs. Launch independent native ReaScripts
  with their own registered action identity and Lua state for `get_action_context`, native `defer`/`runloop`, `atexit`,
  `gfx`, installed modules and extension callbacks. Retain lifecycle records across client reconnects.
- [ ] Qualify callback registration, deregistration, failures and object lifetimes for each installed extension. Native
  script support follows provider rules; it does not instrument arbitrary native callback internals.
- [x] Run long-lived work cooperatively on the REAPER thread using deferred callbacks. Give each job a status, bounded logs,
  progress, result, cancellation request and finalizer. Track any callbacks, UI windows and handles created for it.
- [x] Distinguish client disconnect, elapsed deadline, confirmed cancellation and completed work. An MCP timeout cannot
  forcibly interrupt a blocked native call or modal dialog. Support recovery on reconnect and report lost jobs after a host
  restart.
- [ ] Use a disposable REAPER instance for tests requiring isolation or an OS-level termination deadline. Measure
  responsiveness under load; put bulk analysis outside the REAPER event loop.

**Exit test.** Compare a local script with a bridge-launched copy that imports a module, opens a window, handles deferred
input and returns a result. Cancel it, verify resource cleanup, and repeat after a client disconnect.

Native scripts run in their own Lua state and journal their lifecycle. Bridge handles cannot cross that state boundary.
Managed cooperative jobs remain useful for `mcp.yield`, `mcp.sleep`, `mcp.finally` and `mcp.own`. Journals recover recorded
outcomes after reconnect; arbitrary Lua stacks do not resume after host restart. Neither execution route can preempt a
blocked native call or guarantee cleanup after an OS process crash.

[Deferred scripts, graphics and action context](https://www.reaper.fm/sdk/reascript/reascript.php#advanced) · [Lua coroutines](https://www.lua.org/manual/5.4/manual.html#2.6)

## 5. Exercise the musical workflows

| Area | Acceptance scenario |
| --- | --- |
| Projects and timeline | Switch among saved and unsaved tabs; read and edit tempo, meter, markers, regions, selections and ext-state. Compare revisions and undo effects. |
| Tracks and mixing | Create, name, reorder and group tracks; inspect folders, sends, receives, hardware outputs, channel mapping, volume, pan, mutes and solos. |
| Items, takes and sources | Insert, split, move and trim items; inspect active takes, pooled/looped MIDI, stretch markers and source paths. Verify affected objects. |
| MIDI | Read and write notes, CC, pitch bend, text, SysEx and raw events. Verify channel conventions, tempo changes, looping, take offsets, tick rounding and sort order. |
| FX, instruments and automation | Traverse track, take and container FX; resolve parameter identities; inspect presets, modulation, envelopes, automation items, points and interpolation. |
| Transport and live input | Play, seek, record, use a MIDI editor and react to input; document selected device, focus, recording prerequisites and actual scheduling accuracy. |
| Rendering and audio | Run renders, verify files and metadata; compare accessor samples with rendered post-FX audio using known fixture signals. Respect accessor ownership and main-thread rules. |
| UI, scripts and extensions | Exercise dialogs, docking, `gfx`, ReaImGui, native window handles, controller-triggered scripts and extension actions in an interactive session. |

- [ ] Give large artifacts such as rendered audio, waveform arrays and MIDI dumps an ID, byte count, format, digest, expiry
  and chunked read path. Test cancellation, cleanup and permission to access output paths.
- [ ] Record workflows requiring audio/MIDI hardware, an open plug-in UI, a particular extension or a human response. Route
  audio-thread DSP and native-only hooks to a separate native-extension investigation when Lua cannot access them. Publish
  the exact boundary for each profile.

[REAPER audio accessors](https://www.reaper.fm/sdk/reascript/reascripthelp.html#GetAudioAccessorSamples) · [Native extension SDK](https://www.reaper.fm/sdk/plugin/plugin.php)

## 6. Qualify and distribute each release

- [x] Confirm basic native operation on macOS ARM64. On 2026-12-05, REAPER 7.86 and mcp-reaper 0.1.4 passed a live
  installation smoke check: Cargo installation, all Lua modules, startup-loader invocation, MCP negotiation and discovery,
  project-tab creation, track/MIDI creation, native note readback, saving and test-tab cleanup. The original project was
  restored. This check did not run the full native suites or restart REAPER to verify automatic startup.
- [x] Confirm basic native operation on Windows. A friend's successful manual MCP test was reported on 2026-12-05.
  The Windows/REAPER versions, CPU architecture and exercised workflows have not been recorded; this does not qualify
  both Windows x86_64 and ARM64 or the full native suites.
- [ ] Keep isolated REAPER profiles and fixture projects for Linux x86_64/ARM64, Windows x86_64/ARM64 and macOS ARM64. Run
  binaries and bridge scripts on each target, record host versions, and test the locally bundled Lua version.
- [ ] Run real-host readback for every editing workflow, plus interruption tests for request cleanup, client disconnect,
  project closure, bridge restart, duplicate instances and corrupt or oversized messages.
  Linux x86_64/aarch64 native suites are release gates in v0.1.3; retain their passing run evidence per release.
  Windows/macOS smoke checks are recorded above; full runtime qualification remains open.
- [ ] Validate MCP negotiation, structured results, cancellation and extension availability with independent clients.
  Evaluate adopting the official Rust SDK as transport and job requirements grow. Add Streamable HTTP only with a defined
  client need and access model.
- [ ] Provide ReaperPkg or ReaPack installation and optional startup integration that preserves existing startup scripts.
  Test upgrade and uninstall. Sign distribution archives and qualify macOS signing/notarization
  when credentials are available.
- [ ] Publish the machine-readable coverage manifest alongside each build, including the native run logs, manual verification
  dates and outstanding gaps. Reopen capability records whenever an API, action or dependency changes.

[Official Rust MCP SDK](https://github.com/modelcontextprotocol/rust-sdk) · [REAPER package format](https://www.reaper.fm/sdk/reaper-package-info.txt)
