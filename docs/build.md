# Building and packaging

Use Rust installed with `rustup` and [`just`](https://just.systems/). The
cross-build and packaging recipes require Bash. Packaging also uses `tar`
for Unix targets or `zip` for Windows targets.

```sh
just check
just test
just build
just package
```

## Cross-build Windows and macOS from Linux

Install [`c3c`](https://github.com/c3lang/c3c/releases/tag/v0.8.6) with SDK
download support. Put it on `PATH` or set `C3C` to its executable path. Add the
Rust standard library for the target you want to build.

```sh
rustup target add x86_64-pc-windows-msvc aarch64-pc-windows-msvc aarch64-apple-darwin

just cross x86_64-pc-windows-msvc
just cross aarch64-pc-windows-msvc
just cross aarch64-apple-darwin
```

The build reads the SDKs installed by `c3c` in `${XDG_CACHE_HOME:-$HOME/.cache}/c3`.
It runs `c3c fetch-sdk` for the selected target if the SDK is missing. On a
terminal, `c3c` prompts for the applicable SDK license when it downloads a
new SDK. For unattended builds, `C3_SDK_ACCEPT_LICENSE=1` passes
`--accept-license` to `c3c`. The workflow sets this for its build jobs.

Cargo compiles the Rust program and links it with Rust's bundled LLVM linker
against the SDK. Executables are written under `target/<target>/release/`, or
under `CARGO_TARGET_DIR` when configured. The Windows builds link the C runtime
statically and use the MSVC ABI. The macOS build targets Apple Silicon.

## Archives

```sh
just package x86_64-pc-windows-msvc
just package aarch64-apple-darwin
```

Archives and SHA-256 files are written to `dist/`. Each archive contains the
executable, the Lua bridge under `bridge/`, and instructions. The GitHub
Actions **Packages** workflow uploads an artifact for each target below.
Every package includes the MIT license and the agent's `SKILL.md` guidance.

| Target | Build host | Archive |
| --- | --- | --- |
| Linux x86_64 | Linux x86_64 | `.tar.gz` |
| Linux ARM64 | Linux ARM64 | `.tar.gz` |
| Windows x86_64 | Linux x86_64 with c3c SDK | `.zip` |
| Windows ARM64 | Linux x86_64 with c3c SDK | `.zip` |
| macOS ARM64 | Linux x86_64 with c3c SDK | `.tar.gz` |

## Publish a release

Update the Cargo package version before releasing a new version. Create an
annotated version tag on the release commit and push it:

```sh
git tag -a v0.1.5 -F docs/releases/v0.1.5.md
git push origin v0.1.5
```

Tags matching `v*` run the five package builds and native Linux x86_64/aarch64 REAPER suites. When every check succeeds, the
release job checks all five SHA-256 files and creates a GitHub Release containing
the archives and their checksums. The annotated tag supplies the release notes.
Only this job has permission to write release assets; branch and pull-request
builds publish Actions artifacts.

## Native integration tests

`just test-native` runs the legacy, MIDI, tracks, runtime, timeline, media/workflow, discovery, native script and v0.1.5 suites.
Each suite is also available separately through its `just test-*` recipe. They launch disposable REAPER
instances with private profiles and a dummy audio device. They reuse read-only
plug-in scan caches from the default REAPER resource directory to avoid rescanning
third-party plug-ins on each run. Set `REAPER_RESOURCE_DIR` when using a portable
or nondefault installation. The tests terminate their own process groups on Unix,
including any plug-in scan subprocesses.

CI downloads the official REAPER 7.86 Linux evaluation archives with pinned SHA-256 digests and runs under Xvfb.
The runtime suite covers two simultaneous instances, explicit background-tab calls, typed value round trips,
resource deletion, cancellation, client reconnect, bridge replacement and abrupt host exit.
The workflow suite uses generated audio signals and independently checks samples, statistics and rendered PCM.
Native logs, discovery snapshots and successful tool-call records are retained as Actions artifacts.
The release job bundles both Linux profiles into `mcp-reaper-native-evidence.tar.gz` with a SHA-256 checksum.
Set `MCP_REAPER_EVIDENCE_DIR` and `MCP_REAPER_ARTIFACT_DIR` to retain the same evidence locally.
Pinned REAPER 7.85 comparison hosts exercise genuine cross-build inventory differences. Separate pinned SWS and
ReaImGui profiles test their adapters on both Linux architectures; js_ReaScriptAPI is tested on Linux x86_64,
where its official binary is available. Supplying a provider library makes its native test branch mandatory.
Selected macOS ARM64 REAPER 7.86 suites and provider scenarios have native evidence in [TODO.md](../TODO.md).
Windows retains cross-build and reported manual smoke evidence. Full runtime, plug-in UI and hardware/device
qualification remains specific to each recorded installation.
