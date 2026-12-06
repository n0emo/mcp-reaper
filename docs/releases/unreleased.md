# Unreleased changes since v0.1.5

This includes committed roadmap foundations and the current Windows work.
It is a change summary, not a platform-acceptance or release-publication claim.
The package version remains 0.1.5 until a release version is chosen.

## New public surfaces

- Immutable render, packed-MIDI and pre-FX waveform artifacts. Export jobs,
  SHA-256 descriptors, leases and bounded range reads use
  `start_artifact_export`, `open_artifact`, `read_artifact`, `renew_artifact`
  and `release_artifact`.
- Instance-scoped preference contracts through `list_preferences`,
  `get_preference` and `set_preference`. The production registry is deliberately
  empty: **no preference key is qualified or enabled for writing**.

Existing tool names and the stdio transport remain supported. Streamable HTTP
and migration to the official Rust MCP SDK remain deferred.

## Runtime and protocol

- Hardened producer ownership, request replay, job recovery, retention,
  interruption handling and confined cleanup.
- Explicit typed rejection and uncertain-result handling; legacy output-schema
  validation and preservation of post-dispatch edit warnings.
- Bounded diagnostics, abandoned response cleanup, and generation-aware
  instance discovery.
- Windows artifact-store, analysis-worker and process-identity implementations,
  including private ACLs, handle-based filesystem operations and OS locks.
- Windows fast mode is implemented: a persistent native filesystem helper,
  pinned-slot mailbox, asynchronous Lua scheduler and the normal store/client
  migration. Fast mode is selected only with a verified installed or archive
  companion; the helper checks the selected generation and exact host identity.
  Acceptance is still pending the final native/REAPER evidence pass.
- Without a verified companion, the bridge reports explicit degraded Lua-only
  compatibility rather than silently using steady-state synchronous
  PowerShell. Degraded mode is not fast mode and does not inherit the sub-50 ms
  verified fast-mode metadata target.
- Windows janitor cleanup now has only a narrow, terminal-proof render-copy
  residue allowance (`.render-copy.ps1` after the helper's result and removed
  active marker). It is not a generic non-artifact GC; unknown entries and
  other subsystem metadata remain conservatively pinned. The helper mailbox is
  an explicit external-cleanup boundary owned by the supervisor/Lua side.

## Installation and distribution

- Managed bridge install, upgrade, recovery and uninstall with receipts and
  transactional ownership checks.
- Optional startup integration preserving unrelated startup-script content.
- ReaPack bridge packaging and explicit managed companion provisioning.
- Embedded source/build identity, package and receipt verification, archive
  signing tooling and release-evidence checks.
- Windows installer, executable naming, path-limit, indexer argument and
  failure-classification fixes.

Signing tooling does not imply that a particular release has been signed or
that macOS signing/notarization has been qualified.

## Qualification and development

- Machine-readable installation profiles, capability coverage and native
  observations, with passed, failed, blocked and untested states kept separate.
- Independent Python and TypeScript MCP SDK test clients; these are development
  checks, not server runtime dependencies. The normal Rust MCP server and bridge
  runtime require neither Python nor TypeScript at runtime.
- Expanded offline, adversarial, process-ownership, startup, artifact,
  provisioning and native-workflow suites.
- New offline deferred-scheduler and bridge-fs store/takeover fixtures reproduce
  ticket routing, acknowledgement ordering, project affinity, helper loss and
  the real pinned-slot client/store path without REAPER. The native store
  fixture takes its repository root, private temporary spool and trusted local
  test binary from environment variables rather than user-specific paths.
- Windows disposable dummy-audio profiles, suspended Job Object launch,
  descendant cleanup and bounded diagnostic collection.
- Roadmap contracts, implementation packets and acceptance fixtures.

## Remaining release boundaries

- Freeze both tracked and untracked source after all implementation agents
  finish, then make a fresh selected build and run provenance, archive,
  receipt and native qualification against that exact artifact.
- Fast-mode implementation is present, but full native acceptance is not
  claimed here. Fresh build, selected-binary source identity, real-REAPER
  callback budget and end-to-end Windows evidence remain parent acceptance
  steps.
- Complete the bounded final review and resolve its acceptance blockers.
- Some Windows non-artifact metadata cleanup remains conservatively pinned;
  only the narrow render-copy terminal-proof allowance above is added. Helper
  mailbox removal remains external.
- ARM64 native operation, physical devices, plug-in UI and extension-specific
  workflows require their own recorded qualification; cross-compilation is not
  native qualification.
