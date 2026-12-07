#!/usr/bin/env python3
"""Offline adversarial provider/resource/action conformance tests.

These tests load the production bridge Lua modules with an instrumented fake
REAPER host. They are synthetic structural/conformance checks only. A passing
run does not qualify a native provider, host build, extension version, or UI
section.

Exit codes:
    0  all suites passed
    1  one or more conformance checks failed or a suite crashed
    2  no suitable Lua runtime was available (test prerequisite missing)
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "provider-contracts"
SUITES = (
    "resources",
    "runtime_rollback",
    "workflows",
    "native_scripts",
    "discovery",
)
MINIMUM_LUA = (5, 3)


def find_lua() -> tuple[str, str] | None:
    candidates = []
    configured = os.environ.get("MCP_REAPER_LUA")
    if configured:
        candidates.append(configured)
    candidates.extend(("lua", "lua5.5", "lua5.4", "lua5.3"))

    seen: set[str] = set()
    for candidate in candidates:
        executable = shutil.which(candidate)
        if not executable or executable in seen:
            continue
        seen.add(executable)
        try:
            result = subprocess.run(
                [executable, "-e", "io.write(_VERSION)"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"Lua\s+(\d+)\.(\d+)", result.stdout)
        if result.returncode != 0 or not match:
            continue
        version = (int(match.group(1)), int(match.group(2)))
        if version >= MINIMUM_LUA:
            return executable, f"{version[0]}.{version[1]}"
    return None


def run_suite(lua: str, suite: str, spool: str) -> tuple[int, int, list[str], list[str]]:
    path = FIXTURES / f"{suite}.lua"
    if not path.is_file():
        return 0, 1, [f"{suite}\tmissing fixture {path}"], [f"missing fixture: {path}"]

    environment = os.environ.copy()
    environment["MCP_REAPER_ROOT"] = str(ROOT)
    environment["MCP_REAPER_TEST_SPOOL"] = spool
    try:
        result = subprocess.run(
            [lua, str(path)],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 0, 1, [f"{suite}\ttimed out after 120 seconds"], []

    output = result.stdout
    if output:
        print(output, end="" if output.endswith("\n") else "\n")
    if result.stderr:
        print(result.stderr, end="" if result.stderr.endswith("\n") else "\n", file=sys.stderr)

    passed = failed = 0
    failures: list[str] = []
    for line in output.splitlines():
        if line.startswith("SUMMARY\t"):
            fields = line.split("\t")
            if len(fields) >= 4:
                try:
                    passed += int(fields[2].split()[0])
                    failed += int(fields[3].split()[0])
                except (IndexError, ValueError):
                    pass
        elif line.startswith("DETAIL\t"):
            failures.append(line[len("DETAIL\t") :])

    if result.returncode != 0:
        if failed == 0:
            failures.append(f"{suite}\tsuite exited {result.returncode} without a check detail")
        failed = max(failed, 1)
    return passed, failed, failures, []


def main() -> int:
    found = find_lua()
    if not found:
        print(
            "provider-contracts: SKIP - no Lua >= 5.3 executable found "
            "(set MCP_REAPER_LUA to select one)",
            file=sys.stderr,
        )
        return 2
    lua, version = found
    print(f"provider-contracts: using {lua} (Lua {version})")
    print("provider-contracts: synthetic offline fixtures; this is not native qualification")

    spool = tempfile.mkdtemp(prefix="mcp-reaper-provider-contracts-")
    total_passed = total_failed = 0
    all_failures: list[str] = []
    try:
        for suite in SUITES:
            print(f"provider-contracts: suite {suite}")
            passed, failed, failures, _ = run_suite(lua, suite, spool)
            total_passed += passed
            total_failed += failed
            all_failures.extend(failures)
    finally:
        shutil.rmtree(spool, ignore_errors=True)

    print(f"provider-contracts: {total_passed} passed, {total_failed} failed")
    if all_failures:
        print("provider-contracts: failures")
        for failure in all_failures:
            print(f"  {failure}")
        return 1
    if total_failed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
