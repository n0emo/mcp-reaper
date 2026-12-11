#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."

host=$(rustc -vV | sed -n 's/^host: //p')
target=${1:-$host}
target_dir=${CARGO_TARGET_DIR:-target}
rustflags=()

fetch_sdk() {
    local c3c=${C3C:-c3c}
    if ! command -v "$c3c" >/dev/null; then
        printf 'Install c3c or set C3C to its path to fetch the SDK.\n' >&2
        exit 1
    fi

    if [[ ${C3_SDK_ACCEPT_LICENSE:-0} == 1 ]]; then
        "$c3c" fetch-sdk "$@" --accept-license
    else
        "$c3c" fetch-sdk "$@"
    fi
}

if [[ $host != "$target" ]]; then
    case "$host" in
        *-linux-*|*-apple-darwin) sdk_cache=${XDG_CACHE_HOME:-$HOME/.cache}/c3 ;;
        *)
            printf 'Cross-building is supported from Linux and macOS.\n' >&2
            exit 1
            ;;
    esac

    linker="$(rustc --print sysroot)/lib/rustlib/$host/bin/rust-lld"
    case "$target" in
        x86_64-pc-windows-msvc|aarch64-pc-windows-msvc)
            sdk_arch=x64
            if [[ $target == aarch64-* ]]; then
                sdk_arch=arm64
            fi
            sdk="$sdk_cache/msvc_sdk/$sdk_arch"
            if [[ ! -f $sdk/kernel32.lib || ! -f $sdk/libcmt.lib || ! -f $sdk/libucrt.lib ]]; then
                fetch_sdk windows --arch "$sdk_arch"
            fi
            rustflags=("-Clinker=$linker" -Clinker-flavor=lld-link -Ctarget-feature=+crt-static "-Lnative=$sdk")
            ;;
        aarch64-apple-darwin|x86_64-apple-darwin)
            export SDKROOT="$sdk_cache/MacOSX.sdk"
            if [[ ! -f $SDKROOT/usr/lib/libSystem.tbd ]]; then
                fetch_sdk macos --sdk-version 26.5
            fi
            rustflags=("-Clinker=$linker" -Clinker-flavor=ld64.lld)
            ;;
        *)
            printf 'Build %s on a matching Rust host.\n' "$target" >&2
            exit 2
            ;;
    esac

    if [[ ! -x $linker ]]; then
        printf 'The Rust toolchain is missing its bundled linker at %s.\n' "$linker" >&2
        exit 1
    fi

    # Cargo uses this separator to keep paths with spaces in a single flag.
    printf -v cross_rustflags '%s\x1f' "${rustflags[@]}"
    export CARGO_ENCODED_RUSTFLAGS="${cross_rustflags%$'\x1f'}"
fi

cargo build --locked --release --bin mcp-reaper --target "$target" --target-dir "$target_dir"
if [[ $target != aarch64-pc-windows-msvc ]]; then
    cargo build --locked --release -p reaper_mcp_reaper --target "$target" --target-dir "$target_dir"
fi
