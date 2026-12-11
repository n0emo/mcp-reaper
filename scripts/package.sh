#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."

target=${1:-$(rustc -vV | sed -n 's/^host: //p')}
target_dir=${CARGO_TARGET_DIR:-target}
name="mcp-reaper-$target"
executable=mcp-reaper
extension=tar.gz
case "$target" in
    *-pc-windows-*) executable=mcp-reaper.exe; extension=zip ;;
esac
archive="$name.$extension"
version=$(sed -n 's/^version *= *"\(.*\)"/\1/p' Cargo.toml | head -n 1)
commit=${MCP_REAPER_SOURCE_COMMIT:-}
if [[ -z $commit ]] && command -v git >/dev/null; then
    commit=$(git rev-parse HEAD 2>/dev/null || true)
fi
output=${MCP_REAPER_OUTPUT_DIR:-$PWD/dist}
mkdir -p -- "$output"

# A rebuild invalidates this target's prior detached signatures and records.
clean_target_sidecars() {
    rm -f -- \
        "$output/$archive.sig" \
        "$output/$archive.minisig" \
        "$output/$archive.sha256" \
        "$output/$archive.signature-failure.log" \
        "$output/$archive.openssl.verify-failure" \
        "$output/$archive.minisign.verify-failure" \
        "$output/$archive.codesign" \
        "$output/$archive.notary" \
        "$output/$archive.gatekeeper" \
        "$output/$name.signing.json" \
        "$output/$name.macos-signing.json" \
        "$output/$name.bootstrap.so" \
        "$output/$name.bootstrap.dylib" \
        "$output/$name.bootstrap.dll"
}
clean_target_sidecars
if [[ ${MCP_REAPER_CLEAN_SIDECARS_ONLY:-0} == 1 ]]; then
    printf '%s\n' "$output"
    exit 0
fi

bash scripts/build-release.sh "$target"

# An explicit local macOS executable-signing run must precede the archive.
# Detached archive signing takes place separately, after packaging.
if [[ ${MCP_REAPER_SIGN_MACOS:-0} == 1 && $target != *-apple-darwin ]]; then
    printf 'MCP_REAPER_SIGN_MACOS=1 applies only to *-apple-darwin; skipping for %s.\n' "$target" >&2
fi
if [[ ${MCP_REAPER_SIGN_MACOS:-0} == 1 && $target == *-apple-darwin ]]; then
    macos_state="$output/$name.macos-signing.json"
    macos_args=(
        macos
        --executable "$target_dir/$target/release/$executable"
        --record "$macos_state"
        --allow-blocked
    )
    if [[ -n ${MCP_REAPER_MACOS_SIGN_IDENTITY:-} ]]; then macos_args+=(--identity "$MCP_REAPER_MACOS_SIGN_IDENTITY"); fi
    if [[ -n ${MCP_REAPER_MACOS_KEYCHAIN:-} ]]; then macos_args+=(--keychain "$MCP_REAPER_MACOS_KEYCHAIN"); fi
    if [[ -n ${MCP_REAPER_NOTARY_PROFILE:-} ]]; then macos_args+=(--notary-profile "$MCP_REAPER_NOTARY_PROFILE"); fi
    if [[ -n ${MCP_REAPER_NOTARY_KEY_PATH:-} ]]; then macos_args+=(--notary-key "$MCP_REAPER_NOTARY_KEY_PATH"); fi
    if [[ -n ${MCP_REAPER_NOTARY_KEY_ID:-} ]]; then macos_args+=(--notary-key-id "$MCP_REAPER_NOTARY_KEY_ID"); fi
    if [[ -n ${MCP_REAPER_NOTARY_ISSUER_ID:-} ]]; then macos_args+=(--notary-issuer "$MCP_REAPER_NOTARY_ISSUER_ID"); fi
    bash scripts/sign-package.sh "${macos_args[@]}"
fi
staging=$(mktemp -d "$output/.package.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT

mkdir -p -- "$staging/$name/bridge" "$staging/$name/docs" "$staging/$name/schemas"
cp -- "$target_dir/$target/release/$executable" "$staging/$name/"
cp -R -- bridge/. "$staging/$name/bridge/"
cp -R -- docs/. "$staging/$name/docs/"
cp -R -- schemas/. "$staging/$name/schemas/"
cp -- README.md TODO.md SKILL.md LICENSE "$staging/$name/"

# Document the optional artifact worker beside the executable.  The manifest is
# not a verification claim: installers hash and inspect the referenced binary
# before deploying it.  Without a source commit the archive remains usable and
# the DSP path falls back for large legacy analysis.
if command -v python3 >/dev/null; then
    source_args=()
    if [[ -n $commit ]]; then
        source_args+=(--source-commit "$commit")
    fi
    if [[ -n ${MCP_REAPER_EXPECTED_SOURCE_SHA256:-} ]]; then
        source_args+=(--expected-source-sha256 "$MCP_REAPER_EXPECTED_SOURCE_SHA256")
    fi
    if ! worker_error=$(python3 scripts/package-bridge.py \
            --worker-manifest "$staging/$name/artifact-worker.json" \
            --worker-executable "$staging/$name/$executable" \
            --server-target "$target" \
            --version "$version" \
            --worker-owner package-archive \
            "${source_args[@]+"${source_args[@]}"}" 2>&1); then
        rm -f -- "$staging/$name/artifact-worker.json"
        printf 'Skipping artifact-worker manifest: %s\n' "$worker_error" >&2
    fi
else
    printf 'Skipping artifact-worker manifest: python3 is unavailable.\n' >&2
fi

archive="$name.$extension"
if [[ $extension == zip ]]; then
    if command -v zip >/dev/null; then
        (cd -- "$staging" && zip -q -r "$archive" "$name")
    else
        python3 - "$staging" "$archive" "$name" <<'PY'
import os, sys, zipfile
staging, archive, root = sys.argv[1:4]
with zipfile.ZipFile(os.path.join(staging, archive), "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for dirpath, _, filenames in os.walk(os.path.join(staging, root)):
        for filename in sorted(filenames):
            full = os.path.join(dirpath, filename)
            zf.write(full, os.path.relpath(full, staging))
PY
    fi
else
    tar -C "$staging" -czf "$staging/$archive" "$name"
fi

# Finalize the immutable archive, its compatibility checksum, and bootstrap extension.
mv -f -- "$staging/$archive" "$output/"
(
    cd -- "$output"
    if command -v sha256sum >/dev/null; then
        sha256sum "$archive" > "$archive.sha256"
    else
        shasum -a 256 "$archive" > "$archive.sha256"
    fi
)
case "$target" in
    *-unknown-linux-*)
        cp -- "$target_dir/$target/release/libreaper_mcp_reaper.so" "$output/$name.bootstrap.so"
        ;;
    *-apple-darwin)
        cp -- "$target_dir/$target/release/libreaper_mcp_reaper.dylib" "$output/$name.bootstrap.dylib"
        ;;
    x86_64-pc-windows-msvc)
        cp -- "$target_dir/$target/release/reaper_mcp_reaper.dll" "$output/$name.bootstrap.dll"
        ;;
esac

if [[ ${MCP_REAPER_BUILD_REAPACK:-0} == 1 && ${MCP_REAPER_SKIP_BRIDGE_PACKAGE:-0} != 1 ]]; then
    prerequisite=""
    if ! command -v python3 >/dev/null; then
        prerequisite="python3 is not installed"
    elif [[ -z $commit ]]; then
        prerequisite="no source commit is available (set MCP_REAPER_SOURCE_COMMIT)"
    fi
    if [[ -n $prerequisite ]]; then
        if [[ $release_build == 1 || ${MCP_REAPER_REQUIRE_BRIDGE_PACKAGE:-0} == 1 ]]; then
            printf 'Cannot produce ReaPack package metadata: %s.\n' "$prerequisite" >&2
            exit 1
        fi
        printf 'Skipping ReaPack package metadata: %s.\n' "$prerequisite" >&2
    else
        url_args=()
        if [[ -n ${MCP_REAPER_REAPACK_URL_TEMPLATE:-} ]]; then
            url_args+=(--url-template "$MCP_REAPER_REAPACK_URL_TEMPLATE")
        fi
        if [[ ${MCP_REAPER_REAPACK_PUBLIC:-0} == 1 ]]; then
            url_args+=(--public)
        fi
        python3 scripts/package-bridge.py \
            --format ReaPack \
            --output "$output" \
            --bridge-dir "$PWD/bridge" \
            --version "$version" \
            --source-commit "$commit" \
            --server-archive "$output/$archive" \
            --server-target "$target" \
            "${url_args[@]+"${url_args[@]}"}" \
            > "$output/$name.bridge-package-report.json"
    fi
fi

printf '%s\n' "$output/$archive" "$output/$archive.sha256"
