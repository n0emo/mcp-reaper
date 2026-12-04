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

bash scripts/build-release.sh "$target"

output="$PWD/dist"
mkdir -p -- "$output"
staging=$(mktemp -d "$output/.package.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT

mkdir -p -- "$staging/$name/bridge" "$staging/$name/docs" "$staging/$name/schemas"
cp -- "$target_dir/$target/release/$executable" "$staging/$name/"
cp -R -- bridge/. "$staging/$name/bridge/"
cp -R -- docs/. "$staging/$name/docs/"
cp -R -- schemas/. "$staging/$name/schemas/"
cp -- README.md TODO.md SKILL.md LICENSE "$staging/$name/"

archive="$name.$extension"
if [[ $extension == zip ]]; then
    (cd -- "$staging" && zip -q -r "$archive" "$name")
else
    tar -C "$staging" -czf "$staging/$archive" "$name"
fi

(
    cd -- "$staging"
    if command -v sha256sum >/dev/null; then
        sha256sum "$archive" > "$archive.sha256"
    else
        shasum -a 256 "$archive" > "$archive.sha256"
    fi
)
mv -f -- "$staging/$archive" "$staging/$archive.sha256" "$output/"
printf '%s\n' "$output/$archive" "$output/$archive.sha256"
