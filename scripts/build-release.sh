#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
exec cargo run --locked --quiet -p xtask -- build-release "$@"
