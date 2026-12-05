#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."

coverage=$(mktemp)
trap 'rm -f -- "$coverage"' EXIT
export MCP_REAPER_COVERAGE_FILE="$coverage"

for suite in reaper midi tracks runtime timeline workflows discovery native-scripts; do
    python3 "scripts/test-$suite.py" "$@"
done

python3 scripts/tool-coverage.py "$coverage"
