#!/usr/bin/env python3
"""Offline runtime journal, wire, callback, cancellation and retention tests.

Synthetic structural checks only. This is not native REAPER qualification.
Exit 2 when no suitable Lua runtime is available.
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
FIXTURE = ROOT / "tests" / "fixtures" / "runtime-journal.lua"
# The shipped runtime uses coroutine.close for suspended jobs/finalizers.
MINIMUM_LUA = (5, 4)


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
            result = subprocess.run([executable, "-e", "io.write(_VERSION)"],
                                    capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"Lua\s+(\d+)\.(\d+)", result.stdout)
        if result.returncode == 0 and match and (int(match.group(1)), int(match.group(2))) >= MINIMUM_LUA:
            return executable, f"{match.group(1)}.{match.group(2)}"
    return None


def main() -> int:
    found = find_lua()
    if not found:
        print("runtime-journal: SKIP - no Lua >= 5.4 executable found", file=sys.stderr)
        return 2
    lua, version = found
    print(f"runtime-journal: using {lua} (Lua {version})")
    print("runtime-journal: synthetic offline fixtures; this is not native qualification")
    os.umask(0o022)
    # Windows MAX_PATH: the callback proof name is already bounded, but a long
    # runner prefix pushes its atomic temporary sibling past 259 characters.
    prefix = "mrj-" if os.name == "nt" else "mcp-reaper-runtime-journal-"
    with tempfile.TemporaryDirectory(prefix=prefix) as temporary:
        environment = os.environ.copy()
        environment["MCP_REAPER_ROOT"] = str(ROOT)
        environment["MCP_REAPER_TEST_SPOOL"] = temporary
        environment["MCP_REAPER_LUA"] = lua
        # Degraded-mode Windows PowerShell metadata checks take ~155s on Windows.
        timeout = 360 if os.name == "nt" else 120
        result = subprocess.run([lua, str(FIXTURE)], cwd=ROOT, env=environment,
                                capture_output=True, text=True, timeout=timeout, check=False)
        if result.stdout:
            print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
        if result.stderr:
            print(result.stderr, end="" if result.stderr.endswith("\n") else "\n", file=sys.stderr)
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
