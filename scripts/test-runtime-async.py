#!/usr/bin/env python3
"""Offline deferred-scheduler and bridge-fs takeover fixtures.

These are synthetic Lua checks over the shipped client/runtime sources. The
helper-takeover fixture uses the real pinned-slot framing and store/client code
with an in-process fake helper; it is not native Rust helper or REAPER evidence.
Exit 2 when no Lua >= 5.4 executable is available.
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
MINIMUM_LUA = (5, 4)
FIXTURES = (
    (
        "runtime-async-dispatch",
        ROOT / "tests" / "fixtures" / "runtime-async-dispatch.lua",
        "scheduler",
        "deferred tickets, terminal durability, project affinity and managed jobs; synthetic",
        300,
    ),
    (
        "runtime-helper-takeover",
        ROOT / "tests" / "fixtures" / "runtime-helper-takeover.lua",
        "helper",
        "real bridge-fs framing with an in-process fake helper; not native Rust/REAPER",
        300,
    ),
    (
        "windows-native-bootstrap",
        ROOT / "tests" / "fixtures" / "windows-native-bootstrap.lua",
        "win-bootstrap",
        "native Windows bootstrap APIs vs PowerShell compatibility; synthetic",
        120,
    ),
)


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
        print("runtime-async: SKIP - no Lua >= 5.4 executable found", file=sys.stderr)
        return 2
    lua, version = found
    print(f"runtime-async: using {lua} (Lua {version})")
    os.umask(0o022)
    prefix = "mra-" if os.name == "nt" else "mcp-reaper-runtime-async-"
    failures = 0
    with tempfile.TemporaryDirectory(prefix=prefix) as temporary:
        for name, fixture, directory, label, timeout in FIXTURES:
            spool = Path(temporary) / directory
            spool.mkdir(parents=True, exist_ok=True)
            print(f"{name}: {label}")
            environment = os.environ.copy()
            environment["MCP_REAPER_ROOT"] = str(ROOT)
            environment["MCP_REAPER_TEST_SPOOL"] = str(spool)
            environment["MCP_REAPER_LUA"] = lua
            result = subprocess.run([lua, str(fixture)], cwd=ROOT, env=environment,
                                    capture_output=True, text=True, timeout=timeout,
                                    check=False)
            if result.stdout:
                print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
            if result.stderr:
                print(result.stderr, end="" if result.stderr.endswith("\n") else "\n",
                      file=sys.stderr)
            if result.returncode != 0:
                failures += 1
                print(f"{name}: FAILED (exit {result.returncode})", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
