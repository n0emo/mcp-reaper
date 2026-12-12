#!/usr/bin/env python3
"""Native REAPER smoke check for a ReaperPkg installation on Linux x86_64.

Emulates REAPER's os_linux_x86_64/ package extraction into disposable profiles
(including a path with spaces and Unicode), strips the execute bit before
launch, and verifies that the bundled bootstrap extension fixes permissions,
autostarts the bridge once, registers the MCP REAPER actions, verifies the
reaper-package worker, and persists disabled autostart across restarts.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]["package"]["version"]


def _load_test_reaper():
    spec = importlib.util.spec_from_file_location("test_reaper", ROOT / "scripts" / "test-reaper.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = _load_test_reaper()


def _wait_until(predicate, *, timeout=30.0, message="condition timed out"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(message)


def _extract_reaperpkg_linux(package_path: Path, resource: Path) -> Path:
    """Emulate REAPER's native ReaperPkg extraction for Linux x86_64."""
    resource.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package_path) as archive:
        names = set(archive.namelist())
        assert "reaper-package-info.txt" in names, "missing reaper-package-info.txt"
        for info in archive.infolist():
            name = info.filename
            if info.is_dir() or name == "reaper-package-info.txt":
                continue
            assert not stat.S_ISLNK(info.external_attr >> 16), f"symlink in package: {name}"
            if name.startswith("os_linux_x86_64/"):
                relative = name[len("os_linux_x86_64/"):]
            elif name.startswith("os_"):
                continue
            else:
                relative = name
            dest = (resource / relative).resolve()
            dest.relative_to(resource.resolve())
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(info))
            # Simulate ZIP extraction on POSIX without preserving execute bits.
            dest.chmod(0o644)
    executable = resource / "Scripts" / "mcp-reaper" / "bin" / "mcp-reaper"
    assert executable.is_file(), f"missing extracted executable: {executable}"
    assert (executable.stat().st_mode & 0o100) == 0, "expected non-executable binary pre-launch"
    return executable


@contextmanager
def _mcp_connect(executable: Path, bridge_dir: Path, stderr_log: Path):
    """Spawn the installed server from an unrelated working directory (/tmp)."""
    with stderr_log.open("ab") as mcp_errors:
        with common.run_process(
            [str(executable), "--bridge-dir", str(bridge_dir)],
            cwd="/tmp",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=mcp_errors,
            encoding="utf-8",
        ) as proc:
            yield proc


def _initialize_mcp(mcp):
    initialized = mcp.call("initialize", {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "reaperpkg-native-test", "version": "1"},
    })
    assert initialized["serverInfo"]["name"] == "mcp-reaper", initialized
    mcp.send({"method": "notifications/initialized"})


def _exercise_active_profile(reaper_exe: str, resource: Path, bridge_dir: Path, project_name: str,
                             *, test_autostart_toggle: bool):
    common.prepare_profile(resource, skip_resource_install=True)
    # Simulate default umask 0002 ZIP extraction (0775 dirs / 0664 files) so
    # bootstrap must both add +x and clear group-write for worker verification.
    resource.chmod(0o755)
    (resource / "UserPlugins").chmod(0o755)
    for path in (resource / "Scripts", resource / "Scripts" / "mcp-reaper",
                 resource / "Scripts" / "mcp-reaper" / "bin"):
        if path.exists():
            path.chmod(0o775)
    for item in (resource / "Scripts" / "mcp-reaper").glob("*.lua"):
        item.chmod(0o664)
    (resource / "Scripts" / "mcp-reaper" / "artifact-worker.json").chmod(0o664)
    executable = resource / "Scripts" / "mcp-reaper" / "bin" / "mcp-reaper"
    executable.chmod(0o664)

    project = resource / project_name
    project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env_extra = {"MCP_REAPER_BRIDGE_DIR": str(bridge_dir)}

    with common.launch_resource_host(reaper_exe, resource, project=project, env_extra=env_extra) as host:
        _wait_until(
            lambda: (executable.stat().st_mode & 0o100) != 0,
            timeout=30.0,
            message=f"bootstrap extension did not make {executable} executable; log:\n{host.log.read_text(errors='replace')}",
        )
        _wait_until(
            lambda: len(list((bridge_dir / "instances").glob("*.json"))) >= 1
            if (bridge_dir / "instances").is_dir() else False,
            timeout=30.0,
            message=f"bridge did not autostart in {resource}; log:\n{host.log.read_text(errors='replace')}",
        )
        with _mcp_connect(executable, bridge_dir, resource / "mcp.log") as mcp_proc:
            mcp = common.Mcp(mcp_proc)
            _initialize_mcp(mcp)
            assert mcp.tool("get_project_name", {}) == {"name": project_name}
            tracks = mcp.tool("inspect_tracks", {})["tracks"]
            assert isinstance(tracks, list)

            actions = mcp.tool("execute_lua", {"source": """
local show = reaper.NamedCommandLookup("_MCP_REAPER_SHOW_EXECUTABLE_PATH")
local start = reaper.NamedCommandLookup("_MCP_REAPER_START_BRIDGE")
local toggle = reaper.NamedCommandLookup("_MCP_REAPER_TOGGLE_AUTOSTART")
return {
    show = show,
    start = start,
    toggle = toggle,
    toggle_state = reaper.GetToggleCommandState(toggle),
    resource = reaper.GetResourcePath(),
}
"""})
            assert actions["status"] == "ok", actions
            info = actions["values"][0]
            assert info["show"] > 0 and info["start"] > 0 and info["toggle"] > 0, info
            assert info["toggle_state"] == 1, info

            show_check = mcp.tool("execute_lua", {"source": """
local src = reaper.GetResourcePath() .. "/Scripts/mcp-reaper/"
local json = assert(loadfile(src .. "mcp_reaper_json.lua"))()
local mod = assert(loadfile(src .. "mcp_reaper_show_executable_path.lua"))({})
local res = mod.resolve()
local cfg = mod.build_mcp_config(res.executable, os.getenv("MCP_REAPER_BRIDGE_DIR"))
return { res = res, cfg = cfg, decoded = json.decode(cfg) }
"""})
            assert show_check["status"] == "ok", show_check
            sc = show_check["values"][0]
            assert sc["res"]["ok"] is True, sc
            assert sc["res"]["executable"] == str(executable), sc
            assert sc["decoded"]["mcpServers"]["reaper"]["command"] == str(executable), sc
            assert sc["decoded"]["mcpServers"]["reaper"]["env"]["MCP_REAPER_BRIDGE_DIR"] == str(bridge_dir), sc

            worker_check = mcp.tool("execute_lua", {"source": """
local src = reaper.GetResourcePath() .. "/Scripts/mcp-reaper/"
local json = assert(loadfile(src .. "mcp_reaper_json.lua"))()
local check = function(c, m) if not c then error(m or "check failed", 0) end end
local bridge_dir = os.getenv("MCP_REAPER_BRIDGE_DIR")
local worker = assert(loadfile(src .. "mcp_reaper_analysis_worker.lua"))(
    json, check, {}, {
        source_directory = src,
        store = {
            directory = bridge_dir,
            root = bridge_dir,
            bridge_version = """ + json.dumps(VERSION) + """,
            artifact_worker_protocol = 1,
        },
    }
)
return worker._worker_status()
"""})
            assert worker_check["status"] == "ok", worker_check
            ws = worker_check["values"][0]
            assert ws["available"] is True, ws
            assert ws["build"] == VERSION, ws
            if ws["path"] != str(executable):
                assert ws["path"].encode("latin-1").decode("utf-8") == str(executable), ws

            if test_autostart_toggle:
                toggled = mcp.tool("execute_lua", {"source": """
local cmd = reaper.NamedCommandLookup("_MCP_REAPER_TOGGLE_AUTOSTART")
reaper.Main_OnCommand(cmd, 0)
return {
    state = reaper.GetToggleCommandState(cmd),
    ext = reaper.GetExtState("mcp-reaper", "autostart"),
}
"""})
                assert toggled["status"] == "ok", toggled
                tv = toggled["values"][0]
                assert tv["state"] == 0 and tv["ext"] == "off", tv

    if test_autostart_toggle:
        kb_ini = resource / "reaper-kb.ini"
        if kb_ini.is_file():
            assert "mcp_reaper_show_executable_path.lua" not in kb_ini.read_text(
                encoding="utf-8", errors="replace"), "helper script left duplicate reaper-kb.ini entry"

        shutil.rmtree(bridge_dir, ignore_errors=True)
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with common.launch_resource_host(reaper_exe, resource, project=project, env_extra=env_extra):
            time.sleep(3.0)
            instances = list((bridge_dir / "instances").glob("*.json")) if (bridge_dir / "instances").is_dir() else []
            assert not instances, f"bridge autostarted despite being toggled off: {instances}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True, help="Path to .ReaperPkg to test.")
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()

    if not args.package.is_file():
        parser.exit(2, f"ReaperPkg does not exist: {args.package}\n")
    reaper_exe = shutil.which(args.reaper)
    if reaper_exe is None:
        parser.exit(2, "REAPER is required. Put it on PATH or pass --reaper PATH.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaperpkg-native-") as tmp:
        scratch = Path(tmp)
        scratch.chmod(0o755)

        res1 = scratch / "profile"
        _extract_reaperpkg_linux(args.package, res1)
        _exercise_active_profile(
            reaper_exe, res1, scratch / "spool1", "reaperpkg-smoke.rpp",
            test_autostart_toggle=True,
        )

        res2 = scratch / "REAPER Profile — тест"
        _extract_reaperpkg_linux(args.package, res2)
        _exercise_active_profile(
            reaper_exe, res2, scratch / "spool2", "unicode-smoke.rpp",
            test_autostart_toggle=False,
        )

    print("ReaperPkg native REAPER test passed (auto-chmod, autostart, actions, show-path, worker, Unicode profile, toggle persistence).")


if __name__ == "__main__":
    main()
