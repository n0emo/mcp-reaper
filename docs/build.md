# Building and packaging

Install stable Rust with rustup. Run these commands from the workspace root.

~~~sh
cargo xtask check
cargo xtask test
cargo build --locked --release
cargo xtask package
~~~

The default build produces only the MCP server and its dependencies. Use
`cargo test --locked --workspace` to test every crate directly. The xtask
test command also runs the full workspace and defaults to one test thread
on Windows to avoid starving short-lived heartbeat fixtures. Set
`RUST_TEST_THREADS` to override it. The justfile and old shell entry points
remain available.

| Crate | Responsibility |
| --- | --- |
| `crates/server` | MCP stdio, tool schemas, routing, process probes and build identity |
| `crates/transport` | Instance discovery and filesystem requests and replies |
| `crates/artifacts` | Artifact storage, maintenance, leases and native filesystem operations |
| `crates/analysis` | Audio capture protocol and DSP |
| `crates/render-publisher` | POSIX publication transactions, cancellation and rollback |
| `crates/bootstrap` | REAPER startup extension and actions |
| `crates/xtask` | Workspace checks, cross-builds, archives, checksums and manifest verification |

For a focused check, use a command such as `cargo test -p mcp-reaper-render-publisher`
on Linux or macOS. Shared Lua and schema fixtures remain in `tests/`.
Use [the timing guide](runtime-isolation-timing.md) for native scheduling checks.

End users need neither Python nor Rust. Building platform archives uses Rust.
Maintainer scripts for universal package assembly, optional ReaPack metadata,
signing, independent verification and native qualification still use Python.
Lua 5.4 is needed to exercise the bridge fixtures. The POSIX bridge still uses
system utilities and Perl for operations including worker verification and
file metadata checks.

## Cross-build Windows and macOS from Linux

Install [`c3c`](https://github.com/c3lang/c3c/releases/tag/v0.8.6) with SDK
download support. Put it on `PATH` or set `C3C` to its executable path. Add the
Rust standard library for the target you want to build.

```sh
rustup target add x86_64-pc-windows-msvc aarch64-pc-windows-msvc aarch64-apple-darwin x86_64-apple-darwin

cargo xtask build-release x86_64-pc-windows-msvc
cargo xtask build-release aarch64-pc-windows-msvc
cargo xtask build-release aarch64-apple-darwin
cargo xtask build-release x86_64-apple-darwin
```

The build reads the SDKs installed by `c3c` in `${XDG_CACHE_HOME:-$HOME/.cache}/c3`.
It runs `c3c fetch-sdk` for the selected target if the SDK is missing. On a
terminal, `c3c` prompts for the applicable SDK license when it downloads a
new SDK. For unattended builds, `C3_SDK_ACCEPT_LICENSE=1` passes
`--accept-license` to `c3c`. The workflow sets this for its build jobs.

Cargo compiles the Rust program and the small `bootstrap` extension (`reaper_mcp_reaper`)
and links them with Rust's bundled LLVM linker against the SDK. Executables are
written under `target/<target>/release/`, or under `CARGO_TARGET_DIR` when
configured. The Windows builds link the C runtime statically and use the MSVC
ABI. macOS builds target both Apple Silicon and Intel Macs.

## Archives

```sh
cargo xtask package x86_64-pc-windows-msvc
cargo xtask package aarch64-apple-darwin
```

Archives and SHA-256 files are written to `dist/`. Each archive contains the
executable, the Lua bridge under `bridge/`, a verified
`artifact-worker.json` beside the executable, and instructions. The GitHub
Actions **Packages** workflow uploads an artifact for each target below.
Every package includes the MIT license and the agent's `SKILL.md` guidance.
A rebuild first removes only that target's exact previously-owned signature,
signing-record and checksum sidecars; an unsigned rebuild cannot inherit an old
signature or make last run's files look current.

| Target | Build host | Archive |
| --- | --- | --- |
| Linux x86_64 | Linux x86_64 | `.tar.gz` |
| Linux ARM64 | Linux ARM64 | `.tar.gz` |
| Windows x86_64 | Linux x86_64 with c3c SDK | `.zip` |
| Windows ARM64 | Linux x86_64 with c3c SDK | `.zip` |
| macOS ARM64 | Linux x86_64 with c3c SDK | `.tar.gz` |
| macOS x86_64 | Linux x86_64 with c3c SDK | `.tar.gz` |

Existing archive names, SHA-256 sidecars and manual extraction remain unchanged.
`cargo xtask package` also copies the target's compiled bootstrap extension
(`*.bootstrap.{so,dylib,dll}`) for universal `.ReaperPkg` assembly.

## Universal ReaperPkg

`scripts/package-bridge.py --universal-reaperpkg` assembles one self-contained
`mcp-reaper-v<version>.ReaperPkg` from all six target archives and their
bootstrap extensions:

```sh
python3 scripts/package-bridge.py --universal-reaperpkg \
  --packages-dir dist --output dist
```

The package places shared Lua bridge scripts in `Scripts/mcp-reaper/` (with
`SCRIPT_NO_REG` on support modules and `mcp_reaper_show_executable_path.lua`)
and per-platform binaries, `reaper-package` worker manifests and `UserPlugins/`
bootstrap extensions under `os_linux_x86_64/`, `os_linux_aarch64/`, `os_win_x64/`,
`os_win_arm64ec/`, `os_mac_arm64/`, and `os_mac_x86_64/`.

## Build ReaPack and companion metadata (optional)

`scripts/package-bridge.py` discovers every `bridge/*.lua` module at run time,
validates its name and dependencies, and generates a categorized ReaPack package.
The bridge entry carries `@version` and is registered as `[main=main]`; every
support module is listed as `[nomain]`. Support modules are copied byte-for-byte
from `bridge/`; standalone package discovery is prevented by an explicit
`reapack-index --ignore mcp-reaper/<module>` for each one, not by mutating the
shipped module. The index declares exactly one Main action and no library
actions. The entry carries the ReaPack metadata header followed by the original
bridge entry body.

```sh
# Run after cargo xtask package (or pass an existing companion archive).
python3 scripts/package-bridge.py --format ReaPack --output dist \
  --version "$(sed -n 's/^version *= *"\(.*\)"/\1/p' Cargo.toml | head -n 1)" \
  --source-commit "$(git rev-parse HEAD)" \
  --server-archive dist/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz \
  --server-target x86_64-unknown-linux-gnu
```

Outputs per target:

| File | Meaning |
| --- | --- |
| `reapack-<version>/` | internal staging tree with `.git` and the rebuild marker; not publication material |
| `reapack-public-<version>/` | clean publication tree containing only `index.xml` and index-listed package files |
| `mcp-reaper-<target>.bridge-reapack.tar.gz` | archive of the clean tree; no `.git` or `.mcp-reaper-generated` |
| `mcp-reaper-<target>.bridge-package-manifest.json` | canonical file/destination/digest list |
| `mcp-reaper-<target>.bridge-package.json` | `package.schema.json` input metadata |
| `mcp-reaper-<target>.bridge-companion.json` | companion/worker identity, index and block state |

The indexer is pinned to `reapack-index` **1.2.6**. Install it on the build host
with `gem install reapack-index -v 1.2.6` (Ruby is required). The packager runs
it against a temporary Git repository containing the generated category, then
independently re-reads the complete `<source>` destination list: every module
must be present, exactly one source may carry `main`, and the version and
category must match. A missing or different indexer, a failed index command or
an incomplete destination list is written as an explicit blocked/failed state;
`--strict` makes that state exit non-zero. A hand-written index is never
substituted for the pinned indexer.

### Download URL templates

The download URL template defaults to `file://<generated repository>/$path`,
which makes the generated tree installable from that local scratch repository.
That default is only for local inspection/testing.

Supported placeholders:

| Value | Expansion |
| --- | --- |
| `$path` | repository-relative file path in the generated tree, e.g. `mcp-reaper/mcp_reaper_runtime.lua` (required for public mode) |
| `$package` | repository-relative entry path, `mcp-reaper/mcp_reaper_bridge.lua` |
| `$version` | package version |
| `{source_commit}` | package-bridge substitutes the validated 40-character source commit before invoking the indexer |
| `{version}` | package-bridge substitutes the validated package version before invoking the indexer |
| `$commit` | **rejected**: it would expand to the temporary staging commit, not the source commit |

Public mode is explicit:

```sh
# If the clean dist/reapack-public-0.1.5/ tree is hosted at https://host/reapack-0.1.5/
python3 scripts/package-bridge.py --format ReaPack --output dist \
  --public \
  --url-template 'https://host/reapack-0.1.5/$path' ...
```

`$path` is `mcp-reaper/<filename>`; do not append `mcp-reaper/` to the
template yourself.

`--public` requires a hosted HTTPS template containing `$path`. The packager
rejects local hosts, non-public IP literals and unresolved placeholders. It
checks that each indexed URL equals the configured mapping for that exact file
and downloads it, verifying its length and SHA-256 against the packaged bytes.
Package and release CI reuse those checks for the generated tree and the
downloaded archive. `package.sh` exposes public mode as
`MCP_REAPER_REAPACK_PUBLIC=1` plus `MCP_REAPER_REAPACK_URL_TEMPLATE`.

Publish the clean `reapack-public-<version>/` tree, or the filtered
`mcp-reaper-<target>.bridge-reapack.tar.gz` archive that contains it, at the URL
template base. Do not upload the internal `reapack-<version>/` staging tree or
raw `bridge/*.lua` for the entry: staging contains `.git`/the rebuild marker, and
the entry includes the required metadata header. Support-module files in the
public tree are exact copies of `bridge/*.lua`. The package manifest and package
metadata record the hashes of the generated/downloaded bytes, and public
verification accepts only those exact bytes. Use an immutable tag or
content-addressed host path, never a moving branch. The release sequence is:
generate the tree, publish the clean tree/archive, run the public verification
against the published template, then publish the installable archives.
Keep the verification metadata in CI artifacts.
Regenerate after any byte or path change.

The companion archive is inspected as well. It must contain exactly one
`mcp-reaper` / `mcp-reaper.exe` payload. When the executable advertises the
fixed `mcp-reaper artifact-worker --bridge-dir ABS --job-id ID` command,
protocol v1 is recorded as advertised and its digest/target are retained; an
actual legacy/artifact job remains a native qualification prerequisite. Without
the advertised command the companion/worker state is blocked. A missing
companion archive is likewise blocked rather than fabricated. Reports keep `worker_verified` and
`worker_enabled` false even when the command is advertised, so packaging never
silently enables the ART-03 generation.

The ReaPack report records whether the pinned indexer generated a valid index
and whether hosted file bytes were verified when public mode was requested.
Native package import, dependent-library installation, action registration,
cold start and worker job execution require separate observations on a disposable
REAPER host. Package-only reports mark those checks untested and record that
signing was not checked. `--format ReaperPkg` produces an experimental
`.ReaperPkg` ZIP; its package-only report remains `unqualified` with
`native_import.qualified=false`, and `--strict` refuses it.

`cargo xtask package` always verifies the worker manifest before publishing an archive.
Optional ReaPack metadata generation requires Python and a Git commit. To make
missing prerequisites fatal,
set `MCP_REAPER_REQUIRE_BRIDGE_PACKAGE=1` in release CI. `scripts/test-packaging.py` exercises both formats with fixture archives
and a fixture indexer, including missing/wrong indexers, incomplete indexes,
blocked workers, module collision or omission, digest mismatch and unsafe names.

## Managed bridge installation and startup

`scripts/install-bridge.py` installs a payload directory (for example an
extracted archive's `bridge/`) into a chosen REAPER resource directory:

```sh
python3 scripts/install-bridge.py install \
  --resource-dir "/path/to/REAPER/Resource" \
  --payload /path/to/extracted/bridge \
  --version 0.2.2

# Optional startup integration; default is unchanged/off.
python3 scripts/install-bridge.py install \
  --resource-dir "/path/to/REAPER/Resource" \
  --payload /path/to/extracted/bridge --startup

python3 scripts/install-bridge.py status --resource-dir "$RESOURCE"
python3 scripts/install-bridge.py recover --resource-dir "$RESOURCE"
python3 scripts/install-bridge.py uninstall --resource-dir "$RESOURCE"
```

Repeating `install` upgrades an existing receipt; `upgrade` is an equivalent
explicit subcommand.

Payload destinations are restricted to `Scripts/mcp-reaper/<validated-name>`.
The receipt is `<Resource>/.mcp-reaper/install-receipt.json`; locks, staging and
transaction journals live beside it. All payload names are checked for traversal,
case/Unicode collisions, reserved Windows names and symbolic links. Existing
manual installations require `--adopt-existing` (and must be byte-identical).
Locally modified or unrelated files require the explicit `--replace-modified` or
`--replace-unrelated` conflict resolution. A different receipt or canonical
resource identity is a conflict.

Transactions stage one blob per destination filename, not per shared content
digest, so two byte-identical support modules recover independently. A shebang
line without a final newline is rejected unchanged when startup integration is
requested; the helper never guesses where to splice a block into a broken first
line.

### Optional artifact worker

Normal archives put the executable at the archive root and the bridge under
`bridge/`, with `artifact-worker.json` beside the executable. The manifest
schema v1 is:

```json
{
  "schema_version": 1,
  "kind": "mcp-reaper-artifact-worker",
  "worker_protocol": 1,
  "bridge_version": "0.1.5",
  "target": "aarch64-apple-darwin",
  "path": "mcp-reaper",
  "bytes": 2656768,
  "sha256": "<actual executable SHA-256>",
  "build": {
    "version": "0.1.5",
    "source_commit": "<40 lowercase hex base commit or null>",
    "target": "aarch64-apple-darwin",
    "source": {
      "kind": "git-worktree-sha256-v2",
      "sha256": "<64 lowercase hex exact source-tree digest>",
      "base_commit": "<same 40 lowercase hex base commit or null>",
      "dirty": false
    }
  },
  "owner": {"kind": "package-archive", "name": "mcp-reaper"}
}
```

The exact source identity is read statically from the actual binary. The C-owned
embedded marker contract is one literal line followed by one bounded JSON line:

```text
MCP_REAPER_BUILD_IDENTITY_V1\n
{"schema_version":1,"version":"0.1.5","target":"aarch64-apple-darwin","source":{"kind":"git-worktree-sha256-v2","sha256":"<64hex>","base_commit":"<40hex>|null","dirty":false}}\n
```

The JSON line is at most 16 KiB UTF-8 bytes. `source.kind` must be exactly
`git-worktree-sha256-v2`; `source.sha256` is the V2 exact source-tree/content
identity; `source.base_commit` is explicitly a base commit (40 hex or null when
no Git base exists) and is not evidence that a dirty tree equals HEAD;
`source.dirty` is truthful. A clean release records the known V2 kind,
`dirty:false` and the actual base HEAD; a no-Git build records `null` base, no
synthetic commit, `dirty:true` by default and the exact V2 content hash.
Installer/package code scans the bytes statically
and never executes the binary to learn its identity. Duplicate, conflicting,
malformed, truncated or unterminated markers are rejected. A caller-supplied
base commit must match the embedded base commit, and an optional expected source
SHA-256 must match the embedded exact source SHA-256. A legacy binary without
this marker is not worker-eligible: installation refuses it, packaging omits the
worker manifest, and the bridge's legacy analysis fallback remains available.

`path` is a relative POSIX path resolved against the manifest file's directory
(never the bridge spool); it may not be absolute, contain `..`, contain a
backslash, or escape that directory. The manifest is a description, not a
verification claim. Installation reads the manifest, recomputes the binary
length/hash and architecture, checks target/bridge version/protocol/build/owner,
and never executes the binary. A digest, architecture, target or protocol
mismatch is a conflict; no unverified existing file is run.

By default installation only **verifies** the adjacent archive-paired helper and
reports `verified_adjacent`; it does not install or deploy it. Explicit opt-in
installs the matched worker:

```sh
# Use the archive's adjacent artifact-worker.json.
python3 scripts/install-bridge.py install \
  --resource-dir "$RESOURCE" --payload /path/to/bridge --companion

# Or name an explicit companion; its manifest path must resolve to it.
python3 scripts/install-bridge.py install \
  --resource-dir "$RESOURCE" --payload /path/to/bridge \
  --companion /path/to/source_directory/bin/mcp-reaper
```

Lookup accepts both documented forms:

- **Archive pair:** `artifact-worker.json` is the parent of the bridge source
  directory (`/archive/artifact-worker.json` for `/archive/bridge/`), with
  `owner.kind: "package-archive"` and `path: "mcp-reaper"`.
- **Installed pair:** `artifact-worker.json` sits beside the Lua modules with
  `path: "bin/mcp-reaper[.exe]"`, `owner.kind: "mcp-reaper-install"`, the
  install ID and canonical resource identity.

Installed layout:

- `Scripts/mcp-reaper/artifact-worker.json` — rewritten v1 manifest with
  `path: "bin/mcp-reaper"` (or `.exe`) and an install owner.
- `Scripts/mcp-reaper/bin/mcp-reaper[.exe]` — owned executable.
- `.mcp-reaper/artifact-worker-receipt.json` — private ownership receipt with
  manifest/executable digests, bridge version, target, protocol and build.

The worker receipt is exactly:

```json
{
  "schema_version": 1,
  "kind": "mcp-reaper-artifact-worker-receipt",
  "install_id": "<main install receipt install_id>",
  "resource_identity": "<64 lowercase hex>",
  "bridge_version": "0.1.5",
  "worker_protocol": 1,
  "target": "aarch64-apple-darwin",
  "manifest_path": "Scripts/mcp-reaper/artifact-worker.json",
  "manifest_sha256": "<sha256 of exact installed manifest bytes>",
  "executable_path": "Scripts/mcp-reaper/bin/mcp-reaper",
  "executable_sha256": "<sha256 of exact installed binary>",
  "build": {
    "version": "0.1.5",
    "source_commit": "<40 lowercase hex base commit or null>",
    "target": "aarch64-apple-darwin",
    "source": {
      "kind": "git-worktree-sha256-v2",
      "sha256": "<64 lowercase hex exact source-tree digest>",
      "base_commit": "<same 40 lowercase hex base commit or null>",
      "dirty": false
    }
  },
  "owner": {
    "kind": "mcp-reaper-install",
    "install_id": "<same install_id>",
    "resource_identity": "<same resource_identity>"
  }
}
```

`resource_identity` is `sha256(os.path.normcase(os.path.realpath(resource_dir)))`
over UTF-8 bytes, lowercase hexadecimal. On Windows `normcase` lowercases and
normalizes separators.

The **main** install receipt is
`<Resource>/.mcp-reaper/install-receipt.json`. Its exact v1 shape is:

```json
{
  "schema_version": 1,
  "install_id": "<install id>",
  "package_version": "0.1.5",
  "resource_identity": "<64 lowercase hex>",
  "manifest_sha256": "<64 lowercase hex>",
  "owned_files": [
    {"path": "Scripts/mcp-reaper/mcp_reaper_bridge.lua",
     "sha256": "<64 lowercase hex>", "kind": "bridge_entry"}
  ],
  "startup": {"state": "disabled", "original_file": "absent"},
  "source": {
    "schema_version": 1,
    "kind": "artifact-worker",
    "bridge_version": "0.1.5",
    "worker_protocol": 1,
    "target": "aarch64-apple-darwin",
    "manifest_sha256": "<installed worker manifest sha256>",
    "executable_sha256": "<installed worker binary sha256>",
    "build": {"version": "0.1.5", "source_commit": "<base commit>",
              "target": "aarch64-apple-darwin",
              "source": {"kind": "git-worktree-sha256-v2", "sha256": "<exact tree sha256>",
                         "base_commit": "<base commit or null>", "dirty": false}}
  }
}
```

`source` is added only while a verified managed artifact worker is installed
and is removed when that worker is retired/uninstalled. It binds the worker
receipt to the main installation; a self-consistent worker-only receipt whose
install ID/resource identity/source differs from this main receipt is rejected.
Module ownership is the `owned_files` path/SHA list.

The main receipt `manifest_sha256` is the canonical manifest root digest:

```text
canonical = UTF8(compact JSON with object keys sorted, no spaces, ensure_ascii=false)
  {"files":[{"destination":<path>,"kind":<kind>,"sha256":<sha256>}, ...],
   "name":"mcp-reaper","schema_version":1,"version":<package_version>}
files are sorted lexicographically by destination/path.
manifest_sha256 = lowercase hex SHA-256(canonical)
```

Validation must recompute this digest from the receipt `owned_files` and compare
it to `manifest_sha256`, then hash each actual owned file at its canonical
resource-relative path and compare `owned_files[].sha256`. Mutating owned record
digests or `manifest_sha256` to zeros must invalidate worker availability.

Bindings must compare, not merely presence-check:
receipt `install_id` to both the installed manifest owner and the main install
receipt; `resource_identity` to the canonical resource and manifest owner;
`manifest_sha256` to the exact manifest bytes; `executable_sha256`, `target` and
`worker_protocol` to the exact binary/manifest values; and `build` to the
manifest build. A mismatch is not a verified worker.

Upgrade keeps a matching managed worker only while its receipt and files still
match; a stale version/target is retired only when unchanged. Uninstall removes
only unchanged worker files and reports modified ones as preserved. Without a
provisioned/verified worker, large legacy analysis must continue through the
existing DSP fallback; waveform artifact export may report `worker_unavailable`.

Harnesses can provision a caller-owned resource without writing the repository
or a user-global location:

```sh
python3 scripts/install-bridge.py provision-worker \
  --resource-dir "$SCRATCH_RESOURCE" --bridge-dir "$REPO/bridge" \
  --binary "$TARGET/release/mcp-reaper" --target aarch64-apple-darwin \
  --version 0.2.2 --source-commit "$COMMIT"
```

The importable equivalent is `install_bridge.provision_private_worker(...)`.
It returns the installed `source_directory`, manifest and receipt paths.

Private worker provisioning authenticates the **actual Lua source**, not only the
binary:

- The source directory must be exactly `<source_root>/bridge`; an arbitrary
  `bridge_dir` cannot borrow an unrelated root digest.
- The installable `source_root` is a matching Git worktree root. The normative
  `MCP_REAPER_SOURCE_TREE_V2` digest (same framing/source-path/exclusion/mode/
  symlink/deleted-path semantics as `crates/server/build.rs`) is computed over that root and
  must equal the selected binary's embedded `source.sha256`.
- Every copied bridge `.lua` must be a member of the canonical Git-included
  source set. Ignored/untracked-excluded Lua inside `bridge/`, excluded subtrees,
  escaped symlinks and special files are rejected rather than copied into a
  claimed source identity.
- The computed digest is passed as the installer's expected source SHA-256.
  Bridge bytes/modes are snapshotted before install; after install the source
  snapshot must be unchanged, installed bytes must match it, and the canonical
  digest is recomputed.
- Caller-supplied source manifests are not a trust anchor for private
  provisioning and fail closed. Normal trusted-archive `install --companion`
  remains a separate path and is not presented as a computed full-tree proof.

The reusable production implementation is `scripts/source_provenance.py`; it
does not import test code.
`status` reports the private worker receipt.

`--startup` inserts one uniquely delimited, versioned block into
`Scripts/__startup.lua`. The helper preserves the original BOM, newline style,
permission bits and every byte outside the block. It rejects an unsupported
encoding, zero or multiple markers, a mismatched/edited block or an unowned
block. Insertion occurs before existing code (after a shebang) so a top-level
`return` stays parser-valid. `--no-startup` removes only the exact owned block;
`uninstall` does the same. An originally absent startup file is removed only when
it contains exactly the generated bytes after block removal.

Transactions stage files on the destination volume, serialize by canonical
resource identity with an OS file lock, journal preimage/target digests, rename
payload files, and write the receipt last. A retry resumes only when every
current digest matches the recorded preimage or target; otherwise it preserves
the file and reports a conflict. Upgrade removes retired modules only while they
remain unchanged. Uninstall removes only receipt-owned files whose current digest
matches the receipt; modified files are retained and reported. ReaPack and this
helper must not both claim ownership: use one removal path for each payload.

`python3 scripts/test-packaging.py` covers fresh opt-in/out, adoption, repeated
upgrade/uninstall, BOM/CRLF/mixed newlines, a top-level return, shebang,
duplicate/edited markers, symlinks, stale receipts, concurrent locks, partial
transactions and changed/deleted owned files. `--native-startup` performs two
cold launches only when `REAPER_EXE` names a disposable host; otherwise it reports
a blocked native prerequisite.

On Windows, run `python scripts/test-windows-processes.py --reaper "C:/Program Files/REAPER (x64)/reaper.exe"`
before qualifying a package. This uses a disposable profile to check that
filesystem helpers and detached supervisors have no visible console, retain
their output and failure status, and never retry a failed native launch through
`cmd.exe`. Add `--evidence-dir native-evidence/windows-processes` to retain the
JSON result. REAPER's normal profile and projects are not used for these checks.

## Archive signing

Archives are preserved byte-for-byte after creation. When
`MCP_REAPER_SIGN_ARCHIVE=1`, `cargo xtask package` computes the compatibility
SHA-256 over the final archive and invokes the separate signing worker:

```sh
bash scripts/sign-package.sh sign \
  --archive "dist/mcp-reaper-<target>.<ext>" \
  --target "<rust-target>" \
  --record "dist/mcp-reaper-<target>.signing.json" \
  --allow-blocked \
  [--backend openssl|minisign --key KEY --public-key PUB --fingerprint SHA256]
```

`package.sh` maps `MCP_REAPER_ARCHIVE_SIGNING_BACKEND`,
`MCP_REAPER_ARCHIVE_SIGNING_KEY`, `MCP_REAPER_ARCHIVE_SIGNING_PUBLIC_KEY` and
`MCP_REAPER_ARCHIVE_SIGNING_FINGERPRINT` to the signing CLI (the shorter
`MCP_REAPER_SIGN_*` names remain accepted). Without `--allow-blocked`
(`MCP_REAPER_REQUIRE_SIGNING=1`), a missing key, backend or pin fails the
packaging job (exit 2 for failed, 3 for blocked, 1 for usage).

`MCP_REAPER_SIGN_MACOS=1` runs `sign-package.sh macos --executable
target/<target>/release/mcp-reaper --record dist/<name>.macos-signing.json
--allow-blocked` immediately after the last link and before staging. The archive
signer receives that state through `--macos-state` and merges it into the final
signing record. Set `MCP_REAPER_MACOS_STATE` to merge a state produced by a
separate native workflow. The helper owns detached signatures and signing
records; it must not rewrite the archive. It verifies the signed bytes with the
pinned public identity. For macOS it separately records Developer ID binary
signing, notarization and Gatekeeper; a non-native host or missing credential is
an explicit blocked/untested result, never a synthetic pass. Only public
identifiers, verification times, hashes and scrubbed logs may be stored.
`MCP_REAPER_SIGN_ARCHIVE` remains unset by default, keeping existing unsigned
builds and SHA-256-only publication compatible.

The signing worker's fixture path (`scripts/test-signing.py`) must keep using an
ephemeral key and tampered-archive case; it is separate from the package tests
and no key material is written under `dist/`.

CI integration (the Packages workflow is owned elsewhere):

1. Keep the existing five archive/SHA-256 outputs and naming.
2. Install `reapack-index` 1.2.6 and upload
   `dist/mcp-reaper-<target>.bridge-*` and the filtered ReaPack archive. Do not
   upload the internal `reapack-<version>/` staging tree. The package report
   distinguishes blocked indexer or companion/worker evidence from verified
   metadata.
3. Publish the clean `reapack-public-<version>/` tree, or extract the filtered
   archive into that layout, at an immutable host path. Set
   `MCP_REAPER_REAPACK_URL_TEMPLATE="https://<immutable-host>/<path-to-reapack-version>/\$path"`
   and `MCP_REAPER_REAPACK_PUBLIC=1`. `$path` already contains `mcp-reaper/`.
   `$commit` is unsupported because the indexer would emit the staging commit;
    `{source_commit}` and `{version}` are substituted with the validated source
    commit and package version.
4. GitHub tag builds make public mode mandatory in `package.sh`; a missing
   hosted template or local `file://` index fails packaging. Set
   `MCP_REAPER_REQUIRE_PUBLIC=1` to enforce the same rule outside GitHub.
5. Set `MCP_REAPER_SIGN_ARCHIVE=1` on jobs with an explicit backend/key/pin and
   `MCP_REAPER_REQUIRE_SIGNING=1` only where a missing signature must fail.
   Retain `dist/mcp-reaper-<target>.signing.json` in Actions artifacts. Publish
   actual detached signatures alongside the corresponding archives.
6. After artifact download, run `scripts/sign-package.sh verify` against each
   final archive and trust root, re-run public ReaPack verification, and re-check
   the final SHA-256 files before `gh release create`. Do not mark a blocked
   credential or macOS check as verified.

## Publish a release

Update the Cargo package version before releasing a new version. Create an
annotated version tag on the release commit and push it:

```sh
git tag -a v0.2.2 -F docs/releases/v0.2.2.md
git push origin v0.2.2
```

Tags matching `v*` run the six package builds, assemble and verify the universal
`.ReaperPkg`, and run the Linux `x86_64` REAPER smoke suite (including native
`.ReaperPkg` installation behavior). When every check succeeds, the release job
verifies the final packages and creates a GitHub Release containing the six
platform archives, `mcp-reaper-v<version>.ReaperPkg`, and `SHA256SUMS` (plus
detached signatures when present). Release notes come from the short
`docs/releases/<tag>.md` file. Only this job has permission to write release
assets; branch and pull-request builds publish Actions artifacts.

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
Both Linux profiles remain available in the release workflow's Actions artifacts.
Set `MCP_REAPER_EVIDENCE_DIR` and `MCP_REAPER_ARTIFACT_DIR` to retain the same evidence locally.
Pinned REAPER 7.85 comparison hosts exercise genuine cross-build inventory differences. Separate pinned SWS and
ReaImGui profiles test their adapters on both Linux architectures; js_ReaScriptAPI is tested on Linux x86_64,
where its official binary is available. Supplying a provider library makes its native test branch mandatory.
Selected macOS ARM64 REAPER 7.86 suites and provider scenarios have native evidence in [TODO.md](../TODO.md).
Windows retains cross-build and reported manual smoke evidence. Full runtime, plug-in UI and hardware/device
qualification remains specific to each recorded installation.
