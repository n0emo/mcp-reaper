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

# RT-04/EVD-02 owns its own disposable process group and isolation-run record. It runs
# before the feature suites so a stalled host is diagnosed without their assertions.
for suite in reaper midi tracks runtime runtime-isolation timeline workflows discovery native-scripts v015 preference-surface; do
    if [[ $suite == runtime-isolation && -n ${MCP_REAPER_ISOLATION_TMPDIR:-} ]]; then
        # Keep cloud-disk journal commits outside the scheduler measurement.
        # Only this timing suite uses tmpfs; feature and Rust suites use disk.
        findmnt --target "$MCP_REAPER_ISOLATION_TMPDIR" --output TARGET,FSTYPE,OPTIONS
        TMPDIR="$MCP_REAPER_ISOLATION_TMPDIR" python3 "scripts/test-$suite.py" "$@"
    else
        python3 "scripts/test-$suite.py" "$@"
    fi
done

python3 scripts/tool-coverage.py "$coverage"
