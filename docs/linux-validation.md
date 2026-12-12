# Linux validation

Offline validation, packaging and native REAPER qualification are separate
claims. This document records the offline/build/packaging checks run on one
Linux x86_64 host, the defects fixed by those checks, and the prerequisites that
remain blocked. It is **not** a claim that every Linux architecture, device,
plug-in or REAPER workflow is qualified.

## Host and source state

- CachyOS Linux, kernel `7.3.7-2-cachyos`, `x86_64`.
- Rust/Cargo `1.100.1`, rustfmt `1.11.0`, Python `3.14.10`, Lua `5.5.1` and
  `5.4.9`, OpenSSL `4.1.1`, Node `24.11.0`.
- Source commit `aa44fa94f18f620115b0fb9cf942b3b1a57ae7b7` plus the frozen,
  uncommitted swarm changes. The embedded build identity therefore records
  `dirty: true`; this is not a clean-tagged release build.
- The focused final acceptance ran against source V2 digest
  `95aa55fab667d569f26ec5a344944b1c234feefce91bbe37ef5028f5e5e39594`.
  The final package is rebuilt once more after this documentation freeze; its
  exact source digest, archive SHA-256 and build identity are saved in the
  ignored acceptance evidence rather than rewritten into this file.
- `/tmp` is a 3.7 GiB tmpfs on this host. Heavy scratch/target directories must
  use `/mnt/hdd/mcp-reaper-cache/` or the disk-backed repository `target/`.
  Earlier failures were reproduced as `ENOSPC`, not product failures.

## Reproduce

```sh
export TMPDIR=/mnt/hdd/mcp-reaper-cache/offline/validation
export CARGO_TARGET_DIR="$PWD/native-evidence/swarm-target"

cargo fmt --all -- --check
cargo check --locked --all-targets
cargo clippy --locked --all-targets
cargo build --locked --release
cargo test --locked --workspace
python3 scripts/test-offline.py --self-test

# Focused acceptance after the final native-worker correction.
python3 scripts/test-analysis-offline.py
python3 scripts/test-packaging.py
MCP_REAPER_STATIC_BINARY="$CARGO_TARGET_DIR/release/mcp-reaper" \
  python3 scripts/test-native-provisioning.py
python3 scripts/test-runtime-isolation.py --self-test
MCP_REAPER_BUILD_PROVENANCE_BINARY="$CARGO_TARGET_DIR/release/mcp-reaper" \
  python3 scripts/test-build-provenance.py
```

`CARGO_TARGET_DIR` is deliberately not `target/` here so this validation does
not replace the binary used for real-REAPER suites. The offline runner passes
that path to `build-provenance` and `native-provisioning` through their
documented binary environment variables.

## Results

### Focused final acceptance

These reruns were performed after the native agent's final worker and isolation
fixes, on the frozen tree; they are targeted reruns, not a second complete
70-check run.

| Check | Result |
| --- | --- |
| `cargo fmt --all -- --check` | passed |
| `cargo clippy --locked --all-targets` | passed, warnings only (no `-D warnings`) |
| `cargo test --locked` | passed |
| `scripts/test-analysis-offline.py` | passed (`analysis offline tests passed`) |
| `scripts/test-packaging.py` | 47/47 passed |
| `scripts/test-native-provisioning.py` | passed |
| `scripts/test-runtime-isolation.py --self-test` | passed |
| `scripts/test-build-provenance.py` | 12/12 passed |
| `scripts/test-offline.py --self-test` | passed |
| Python compile, Bash syntax, `luac5.4 -p`, `luac5.5 -p` | passed |

`build-provenance` reported identity
`source=95aa55fab667d569f26ec5a344944b1c234feefce91bbe37ef5028f5e5e39594`,
`target=x86_64-unknown-linux-gnu`, `dirty=true`, and matched the freshly built
release executable.

### Earlier complete run and its resolution

A complete 70-check `--include-conditional` run was executed earlier
(`2026-12-07T13:46:30Z` to `14:00:38Z`) against the then-current tree. It
reported **63 passed, 2 failed, 5 blocked**. The two failures were
`analysis.lua-offline` and `packaging.offline`, both caused by the native
agent's in-progress
`bridge/mcp_reaper_analysis_worker.lua:738: attempt to concatenate a nil value
(field 'directory')`. The same error also failed `native-provisioning` and
`isolation.self-test` reruns at that time.

After the native corrections, the focused gates above all pass. No second
complete 70-check run was performed, so this document does **not** claim a
fictional full green run; it records the earlier full result and the later
targeted passes.

### Still blocked or externally qualified

| Item | Reason |
| --- | --- |
| `mcp-clients.synthetic` | Python `mcp` module is not installed |
| `mcp-cancellation-observation` | pinned Python MCP client and TypeScript SDK fixture are absent |
| ReaPack index metadata | Ruby `reapack-index` 1.2.6 is not installed; report state `blocked` |
| ARM64 build/native tests | no ARM64 Linux host; `build-release.sh` refuses an `aarch64-unknown-linux-gnu` target from this x86_64 host |
| Windows/macOS cross packages | no `c3c` SDK and no Windows `zip` prerequisite on this host |
| Native isolation heartbeat budget | native agent measured a host floor of p95 ~81 ms versus the unrelaxed 50 ms requirement, also with bare REAPER and no MCP; this remains a native-host acceptance limit, not an offline pass |
| Native REAPER qualification | separate native agent/harness; ordinary native suites and the 107-region render pass were reported there, but that is not claimed by this offline record |

## Linux packaging

The host `x86_64-unknown-linux-gnu` package is built with:

```sh
TMPDIR=/mnt/hdd/mcp-reaper-cache/offline/package \
CARGO_TARGET_DIR="$PWD/native-evidence/swarm-target" \
MCP_REAPER_OUTPUT_DIR=/mnt/hdd/mcp-reaper-cache/offline/linux-dist \
MCP_REAPER_SOURCE_COMMIT="$(git rev-parse HEAD)" \
bash scripts/package.sh x86_64-unknown-linux-gnu
```

An earlier archive at source digest
`5334143088ab238abbdbbbf7701f375d0fb1340d768fb7a61bcc655f8d503c5c`
passed `release-verification.py package`. It contained the executable with mode
`0755`, 34 bridge Lua modules, `artifact-worker.json`, schemas and docs; its
SHA-256 sidecar verified.

A later package on the then-still-changing tree correctly failed source-identity
verification because `bridge/mcp_reaper_bridge.lua` changed between build and
verification. The frozen final package is rebuilt after this document, and its
exact identity/hashes are retained in
`/mnt/hdd/mcp-reaper-cache/offline/final-acceptance.json`.

The bridge package report is `state: blocked` with `blocked: ["indexer"]` until
`reapack-index` 1.2.6 is available. No hosted/public ReaPack verification or
publishing was attempted. No signing credentials were used.

## Defects fixed in this pass

- `tests/artifacts_lua.lua`: GNU `stat -f %Lp` exits nonzero but still writes
  filesystem information to stdout, so the old one-line fallback read the wrong
  line and reported the `0600` reservation check as failed. The helper now
  tries GNU and BSD forms and accepts only a numeric mode line.
- `scripts/test-build-provenance.py`: the source-proof fixture hardlinked every
  repository file into its temporary root. That fails with `EXDEV` whenever the
  checkout and temp root are on different filesystems. It now falls back to a
  byte-for-byte `shutil.copy2`.
- `scripts/test-packaging.py`: the receipt-tamper test hardcoded
  `x86_64-unknown-linux-gnu` as a foreign target, which is identical on an
  x86_64 Linux host. It now picks any different supported target.
- `scripts/test-offline.py`: `build-provenance` and `native-provisioning` now
  receive the same `CARGO_TARGET_DIR`-aware release binary that the registry
  uses for its prerequisite. The runner self-test covers that wiring.
- `scripts/test-native-boundary.py`: Git pin detection walked up into an
  enclosing repository. A fixture under a repository-local `TMPDIR` inherited
  the mcp-reaper HEAD instead of having no revision. Only a checkout rooted at
  the SDK path now contributes a revision.
- `crates/server/tests/maintenance_schedule.rs`: the idle-maintenance test asserted payload
  removal immediately after observing `state: retired`, before the concurrent
  sweep finished unlinking. It now waits for payload removal too. Startup/idle
  deadlines were raised to 3 seconds while remaining well below the 10-second
  interval that proves startup-only maintenance.

## Architecture and scope limits

- Only x86_64 Linux was executed. Linux ARM64 packages and native runs require
  an ARM64 runner/host; cross-building Linux ARM64 from this x86_64 host is not
  implemented.
- `release-verification.py` checks ELF architecture for both Linux targets, but
  that is file inspection, not ARM64 execution.
- Native REAPER tests, physical audio devices, plug-in UIs and extension
  workflows require their own recorded host evidence. A passing offline suite
  or package is not native qualification.
- The source remained dirty during this validation. Clean release provenance,
  archive identity and final ReaPack/signing publication must be regenerated
  after the source freeze and any version/tag decision.
