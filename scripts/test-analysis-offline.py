#!/usr/bin/env python3
"""Run the ART-03 analysis-worker Lua protocol/security offline tests."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lua", default=None, help="Lua interpreter (default: lua on PATH)")
    args = parser.parse_args(argv)
    lua = args.lua or shutil.which("lua")
    if not lua:
        print("test-analysis-offline: lua interpreter is unavailable", file=sys.stderr)
        return 2
    completed = subprocess.run(
        [lua, str(ROOT / "tests" / "analysis_offline.lua")],
        cwd=ROOT,
        text=True,
        check=False,
    )
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
