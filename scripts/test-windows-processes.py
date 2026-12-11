#!/usr/bin/env python3
"""Check hidden Windows helper launches in a disposable, real REAPER profile."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("windows_process_common", ROOT / "scripts/test-reaper.py")
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "C:/Program Files/REAPER (x64)/reaper.exe"))
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    if os.name != "nt" or not Path(args.reaper).is_file():
        print("BLOCKED: Windows and a native REAPER installation are required")
        return 2
    if args.evidence_dir:
        args.evidence_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mcp-windows-processes-", dir=args.evidence_dir) as temporary:
        resource = Path(temporary).resolve()
        resource.relative_to((args.evidence_dir or Path(tempfile.gettempdir())).resolve())
        common.prepare_profile(resource, skip_resource_install=True)
        (resource / "Scripts").mkdir()
        fixture = ROOT / "tests/fixtures/windows-processes.lua"
        (resource / "Scripts/__startup.lua").write_text(f'dofile([==[{fixture}]==])\n', encoding="utf-8")
        project = resource / "empty.rpp"
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        env = {**os.environ, "MCP_REAPER_ROOT": str(ROOT), "MCP_REAPER_WINDOWS_PROCESS_RESOURCE": str(resource)}
        report = resource / "result.json"
        with (resource / "host.log").open("wb") as log:
            command = [args.reaper, "-newinst", "-nosplash", "-ignoreerrors", "-cfgfile", str(resource / "reaper.ini"), str(project)]
            with common.run_process(command, cwd=resource, env=env, stdout=log, stderr=subprocess.STDOUT,
                                    startupinfo=startup, label="windows-hidden-process-regression") as process:
                deadline = time.monotonic() + 90
                while not report.exists() and time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError(f"REAPER exited before writing evidence: {process.returncode}")
                    time.sleep(0.05)
                if not report.exists():
                    raise RuntimeError("REAPER helper regression timed out")
                result = json.loads(report.read_text(encoding="utf-8"))
                process.wait(timeout=10)
                if args.evidence_dir:
                    (args.evidence_dir / "windows-processes.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
                assert result["ok"], result
                assert process.returncode == 0, process.returncode
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
