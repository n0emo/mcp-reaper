#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."

if [[ -n ${MCP_REAPER_EVIDENCE_DIR:-} ]]; then
    mkdir -p -- "$MCP_REAPER_EVIDENCE_DIR"
    coverage="$MCP_REAPER_EVIDENCE_DIR/tool-calls.jsonl"
    : > "$coverage"
else
    coverage=$(mktemp)
    trap 'rm -f -- "$coverage"' EXIT
fi
export MCP_REAPER_COVERAGE_FILE="$coverage"

for suite in reaper midi tracks runtime timeline workflows discovery native-scripts v015; do
    python3 "scripts/test-$suite.py" "$@"
done

python3 scripts/tool-coverage.py "$coverage"
