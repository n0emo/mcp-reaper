#!/usr/bin/env python3
"""Run the ART-03 worker cleanup and Lua protocol/security offline tests."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lua", help="Lua interpreter (defaults to MCP_REAPER_LUA, LUA or lua on PATH)")
    args = parser.parse_args(argv)
    if os.name == "posix":
        if not shutil.which("perl"):
            print("test-analysis-offline: worker cleanup checks require Perl", file=sys.stderr)
            return 2
        cleanup = subprocess.run(
            [sys.executable, str(ROOT / "tests" / "analysis_worker_cleanup.py")],
            cwd=ROOT,
            check=False,
        )
        if cleanup.returncode:
            return cleanup.returncode
    lua = args.lua or os.environ.get("MCP_REAPER_LUA") or os.environ.get("LUA") or shutil.which("lua")
    if not lua:
        print("test-analysis-offline: lua interpreter is unavailable", file=sys.stderr)
        return 2
    command = [lua, str(ROOT / "tests" / "analysis_offline.lua")]
    if os.name != "posix":
        command.append("--capture-only")
        print(
            "Running capture checks only. POSIX-only checks skipped here include worker cleanup "
            "sentinels, installation and manifest security, protocol validation, source changes "
            "and deadlines. Run the full suite on Linux (including WSL) or macOS.",
            flush=True,
        )
    completed = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        check=False,
    )
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
