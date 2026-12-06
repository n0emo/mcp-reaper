#!/usr/bin/env bash
# DIST-03: explicit detached signing and verification for final archive bytes.
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
exec python3 scripts/signing.py "$@"
