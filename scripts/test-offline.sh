#!/usr/bin/env bash
# Convenience wrapper for the deterministic offline acceptance runner.
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
exec python3 scripts/test-offline.py "$@"
