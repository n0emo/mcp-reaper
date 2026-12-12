# Windows validation

Implementation and native qualification are separate. A successful build, a
mock bridge, or an offline DSP vector does not verify every REAPER API, plug-in,
device, UI context, or supported CPU architecture.

## Reproduce the checks

From PowerShell, with stable Rust, Python 3.10+ and Lua 5.3+ available
(use Lua 5.4+ for the deferred-scheduler fixtures):

```powershell
cargo fmt --all -- --check
cargo test --locked --workspace
cargo build --locked --release
python scripts/test-offline.py --include-conditional --summary native-evidence/offline-summary.json
```

The conditional SDK-client check needs the pinned dependencies under
`tests/fixtures/mcp-clients/`. The runner distinguishes missing prerequisites
from observed failures. `native-evidence/` is ignored by Git; keep raw logs and
local paths there rather than committing them.

The offline deferred-scheduler and bridge-fs takeover fixtures need a local
Lua 5.4+ interpreter. Set `MCP_REAPER_LUA` to its actual path, or put `lua` on
`PATH`, then run:

```powershell
python scripts/test-runtime-async.py
```

The Windows native store fixture uses the real pinned slot/client/store path
against a trusted local test binary. Use an empty disposable spool, never a
working bridge spool, and keep the environment generic rather than hardcoding a
developer home directory:

```powershell
$Repo = (Resolve-Path .).Path
$Lua = $env:MCP_REAPER_LUA
if (-not $Lua) { $Lua = (Get-Command lua).Source }
$Spool = Join-Path ([IO.Path]::GetTempPath()) ("mcp-reaper-store-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $Spool | Out-Null
$env:MCP_REAPER_ROOT = $Repo
$env:MCP_REAPER_TEST_SPOOL = $Spool
$env:MCP_REAPER_BRIDGE_FS_BINARY = (Resolve-Path target/debug/mcp-reaper.exe).Path
& $Lua tests/fixtures/runtime-bridge-fs-store.lua
```

The fixture launches no REAPER process. A debug binary is suitable for this
offline protocol reproduction only; it is not release provenance or a
substitute for the selected fresh release binary.

## Fast mode and degraded mode

Windows fast mode is implemented in the native helper and Lua async
mailbox/scheduler/store migration, but **implementation is not acceptance**.
End-to-end native acceptance, real-REAPER callback-budget evidence and the
selected fresh release remain parent release gates.

- Fast mode is used only with a verified installed or archive companion:
  receipt/archive placement, generation, embedded build plus bridge-manifest
  identity, executable hash and PE architecture must verify before the
  supervisor launches the helper.
- The helper holds the exact host process identity and a generation fence. Its
  mailbox is externally cleaned after exit; the helper does not act as a
  generic metadata or unknown-directory GC.
- Without a verified companion, the bridge identifies itself as explicit
  degraded Lua-only compatibility. Degraded mode is not fast mode, does not
  silently use steady-state synchronous PowerShell, and does not inherit the
  sub-50 ms verified fast-mode metadata target.
- The normal Rust MCP server and bridge runtime still require no Python or
  TypeScript at runtime. Those SDK clients are development checks only.
- The fast-mode filesystem helper uses a same-user cooperating-writer security
  model. It prevents path substitution, reparse/ADS/hard-link tricks, stale
  generations and slot replacement; it is not a MAC or protection against
  arbitrary malicious code already running as the same user.

REAPER does not need to be on `PATH`. Pass its full executable path:

```powershell
python scripts/test-reaper.py --reaper 'C:\Program Files\REAPER (x64)\reaper.exe'
```

The native suites use disposable profiles and projects. Do not point them at a
working project or install their startup scripts into your normal REAPER
resource directory. Native UI tests can display windows; desktop placement is
an operator/environment concern, not an MCP server capability.

On Windows the harness selects REAPER's dummy device in the disposable
profile's `[audioconfig]` section (`mode=4`, 44,100 Hz, 1,024-frame blocks).
This avoids device-selection dialogs and does not qualify a physical audio
device. An existing local REAPER registration may be copied into the disposable
profile to avoid a blocking evaluation dialog. Do not include registration files
in evidence or distribution packages.

## Scope

Record the Windows build, CPU architecture, REAPER version, exact source/build
identity, filesystem, installed extensions, and commands alongside results.
Windows ARM64 needs its own native run; cross-checking it from x64 is not
qualification.

The application-preference registry remains intentionally empty. Unknown keys
must fail closed; adding a Windows implementation does not independently
qualify a preference provider or authorize arbitrary INI edits.

Fast-mode implementation and archive/install verification now exist, but this
document does not claim full native acceptance. Until the parent records the
selected fresh release, real-REAPER callback timing and native qualification
evidence, report fast mode as implemented and acceptance-pending. Do not extend
a verified fast-mode measurement to the explicit degraded path.

## Artifact backends

The Windows Rust store implements artifact staging/publication, quotas,
immutable range reads, leases, retirement and artifact tombstones. Its tests
include lock contention, junction substitution, alternate streams, tampering
and external-sentinel preservation. The worker has separate tests for DSP,
control publication, cancellation, heartbeat loss and directory substitution.
These are native Windows filesystem/protocol tests, not REAPER capture tests.

The Windows janitor does **not** implement the POSIX subsystem-specific cleanup
of non-empty job journals, requests, worker directories, edit requests, native
scripts, callback observations or general render residue. It pins those trees
and reports pending cleanup. The only render allowance is narrow: the private
`.render-copy.ps1` helper may be reclaimed only for an exact `render_copy`
reservation with a token-bound terminal result and no `.render-copy-active`
marker. An active copy or unrelated file still pins. The helper mailbox
(`bridge-fs-v1/<session>/`) is also an external-cleanup boundary, not part of
generic metadata GC. Do not equate an artifact-store pass with complete Windows
maintenance acceptance.

The managed installer preflights Windows paths before creating transaction
state. Resource paths whose added staging/recovery paths exceed supported
Windows path limits are rejected; choose a shorter managed installation path.
This is separate from coverage-evidence assembly, which supports long output
paths.
