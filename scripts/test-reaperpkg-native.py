#!/usr/bin/env python3
"""Native REAPER smoke check for a ReaperPkg installation on Linux, macOS, and Windows.

Emulates REAPER's platform package extraction into disposable profiles
(including a path with spaces and Unicode), verifies bootstrap binary
materialization/permissions, autostarts the bridge once, registers the MCP
REAPER actions, checks all native extension APIs, verifies the reaper-package
worker, and persists disabled autostart across restarts.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import platform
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


def _package_prefix() -> str:
    machine = platform.machine().lower()
    if os.name == "nt":
        if machine in ("amd64", "x86_64"):
            return "os_win_x64/"
        if machine in ("arm64", "aarch64"):
            return "os_win_arm64ec/"
    elif sys.platform == "darwin":
        if machine in ("arm64", "aarch64"):
            return "os_mac_arm64/"
        if machine in ("x86_64", "amd64"):
            return "os_mac_x86_64/"
    elif sys.platform.startswith("linux"):
        if machine in ("x86_64", "amd64"):
            return "os_linux_x86_64/"
        if machine in ("aarch64", "arm64"):
            return "os_linux_aarch64/"
    raise AssertionError(f"unsupported platform for ReaperPkg check: {os.name}/{sys.platform}/{machine}")


def _extract_reaperpkg(package_path: Path, resource: Path) -> Path:
    """Emulate REAPER's native ReaperPkg extraction for the current host."""
    prefix = _package_prefix()
    resource.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package_path) as archive:
        names = set(archive.namelist())
        assert "reaper-package-info.txt" in names, "missing reaper-package-info.txt"
        for info in archive.infolist():
            name = info.filename
            if info.is_dir() or name == "reaper-package-info.txt":
                continue
            assert not stat.S_ISLNK(info.external_attr >> 16), f"symlink in package: {name}"
            if name.startswith(prefix):
                relative = name[len(prefix):]
            elif name.startswith("os_"):
                continue
            else:
                relative = name
            dest = (resource / relative).resolve()
            dest.relative_to(resource.resolve())
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(info))
            if os.name != "nt":
                # Simulate ZIP extraction on POSIX without preserving execute bits.
                dest.chmod(0o644)
    bin_dir = resource / "Scripts" / "mcp-reaper" / "bin"
    if os.name == "nt":
        staged = bin_dir / "mcp-reaper.bin"
        executable = bin_dir / "mcp-reaper.exe"
        assert staged.is_file(), f"missing extracted staged binary: {staged}"
        assert not executable.exists(), f"unexpected unmaterialized executable pre-launch: {executable}"
        return executable
    executable = bin_dir / "mcp-reaper"
    assert executable.is_file(), f"missing extracted executable: {executable}"
    assert (executable.stat().st_mode & 0o100) == 0, "expected non-executable binary pre-launch"
    return executable


@contextmanager
def _mcp_connect(executable: Path, bridge_dir: Path, stderr_log: Path):
    """Spawn the installed server from an unrelated temp working directory."""
    with stderr_log.open("ab") as mcp_errors:
        with common.run_process(
            [str(executable), "--bridge-dir", str(bridge_dir)],
            cwd=tempfile.gettempdir(),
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


def _assert_zero_windows_startup_spawns(trace_path: Path):
    text = _wait_until(
        lambda: trace_path.read_text(encoding="utf-8", errors="replace")
        if trace_path.is_file() and "spawn_counts" in trace_path.read_text(encoding="utf-8", errors="replace")
        else None,
        timeout=10.0,
        message=f"missing lua_spawns entry in {trace_path}",
    )
    spawn_counts = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if row.get("source") == "lua_spawns" and row.get("event") == "spawn_counts":
            spawn_counts = {}
            for part in (row.get("detail") or "").split(","):
                if "=" in part:
                    key, val = part.split("=", 1)
                    spawn_counts[key.strip()] = int(val.strip())
    assert spawn_counts is not None, text
    assert spawn_counts.get("capture") == 0, spawn_counts
    assert spawn_counts.get("launch") == 0, spawn_counts
    # Journal scans run on deferred turns after the verified helper attaches.
    # Check its launch here and exercise the inventory API directly below.
    assert spawn_counts.get("native_launch", 0) >= 1, spawn_counts


def _exercise_active_profile(reaper_exe: str, resource: Path, bridge_dir: Path, project_name: str,
                             *, test_autostart_toggle: bool):
    common.prepare_profile(resource, skip_resource_install=True)
    executable = resource / "Scripts" / "mcp-reaper" / "bin" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
    if os.name != "nt":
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
        executable.chmod(0o664)

    project = resource / project_name
    project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
    if os.name != "nt":
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Windows Lua reads environment variables through the ANSI code page.
    # Keep tracing independent of the Unicode resource path under test.
    trace_path = bridge_dir.with_suffix(".startup-trace.jsonl")
    env_extra = {
        "MCP_REAPER_BRIDGE_DIR": str(bridge_dir),
        "MCP_REAPER_STARTUP_TRACE": str(trace_path),
    }

    with common.launch_resource_host(reaper_exe, resource, project=project, env_extra=env_extra) as host:
        _wait_until(
            (lambda: executable.is_file()) if os.name == "nt"
            else (lambda: (executable.stat().st_mode & 0o100) != 0),
            timeout=60.0 if os.name == "nt" else 30.0,
            message=f"bootstrap extension did not prepare {executable}; log:\n{host.log.read_text(errors='replace')}",
        )
        _wait_until(
            lambda: len(list((bridge_dir / "instances").glob("*.json"))) >= 1
            if (bridge_dir / "instances").is_dir() else False,
            timeout=60.0 if os.name == "nt" else 30.0,
            message=f"bridge did not autostart in {resource}; log:\n{host.log.read_text(errors='replace')}",
        )
        if os.name == "nt":
            _assert_zero_windows_startup_spawns(trace_path)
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

            if os.name == "nt":
                native_apis = mcp.tool("execute_lua", {"source": """
local api_ver = reaper.MCPReaper_ApiVersion()
local info_ok, ext_info = reaper.MCPReaper_ExtensionInfo()
local id_ok, id_val = reaper.MCPReaper_ProcessIdentity("self")
local spool = assert(os.getenv("MCP_REAPER_BRIDGE_DIR"))
local sep = package.config:sub(1, 1)
local sub_dir = spool .. sep .. "native-api-check"
local dir_ok, dir_err = reaper.MCPReaper_EnsurePrivateDir(sub_dir, spool, false)
local tmp_file = sub_dir .. sep .. "test.tmp"
local dst_file = sub_dir .. sep .. "test.json"
local pub_ok, pub_err = reaper.MCPReaper_PrivatePublish(tmp_file, dst_file, '{"ok":true}')
local f = io.open(dst_file, "rb")
local pub_read = f and f:read("*a") or nil
if f then f:close() end
local inv_ok, inv_listing = reaper.MCPReaper_ScopedInventory(spool, "native-api-check", 64, "")
local inv_abs_ok, inv_absent = reaper.MCPReaper_ScopedInventory(spool, "native-api-missing", 64, "")
local launch_ok, launch_err = reaper.MCPReaper_LaunchHidden("C:\\\\Windows\\\\System32\\\\cmd.exe", "cmd.exe /c exit 0")
return {
    api_ver = api_ver,
    info_ok = info_ok,
    ext_info = ext_info,
    id_ok = id_ok,
    id_val = id_val,
    dir_ok = dir_ok,
    dir_err = dir_err,
    pub_ok = pub_ok,
    pub_err = pub_err,
    pub_read = pub_read,
    inv_ok = inv_ok,
    inv_listing = inv_listing,
    inv_abs_ok = inv_abs_ok,
    inv_absent = inv_absent,
    launch_ok = launch_ok,
    launch_err = launch_err,
}
"""})
                assert native_apis["status"] == "ok", native_apis
                api_info = native_apis["values"][0]
                assert api_info["api_ver"] == 1, api_info
                assert api_info["info_ok"] is True, api_info
                assert "v1:windows:" in api_info["ext_info"] and "pid=" in api_info["ext_info"], api_info
                assert api_info["id_ok"] is True, api_info
                assert api_info["id_val"].startswith("alive\t") and api_info["id_val"].endswith("\twindows-creation-handle"), api_info
                assert api_info["dir_ok"] is True and api_info["dir_err"] == "", api_info
                assert api_info["pub_ok"] is True and api_info["pub_err"] == "", api_info
                assert api_info["pub_read"] == '{"ok":true}', api_info
                assert api_info["inv_ok"] is True and api_info["inv_listing"].startswith("readable\n"), api_info
                assert "746573742e6a736f6e file 11 " in api_info["inv_listing"], api_info
                assert api_info["inv_abs_ok"] is True and api_info["inv_absent"] == "absent", api_info
                assert api_info["launch_ok"] is False and bool(api_info["launch_err"]), api_info
            else:
                native_apis = mcp.tool("execute_lua", {"source": """
local api_ver = reaper.MCPReaper_ApiVersion()
local info_ok, ext_info = reaper.MCPReaper_ExtensionInfo()
local id_ok, id_val = reaper.MCPReaper_ProcessIdentity("self")
local dir_ok, dir_val = reaper.MCPReaper_EnsurePrivateDir("a", "b", false)
local pub_ok, pub_val = reaper.MCPReaper_PrivatePublish("a", "b", "c")
local launch_ok, launch_val = reaper.MCPReaper_LaunchHidden("a", "b")
local inv_ok, inv_val = reaper.MCPReaper_ScopedInventory("a", "b", 16, "")
return {
    api_ver = api_ver,
    info_ok = info_ok,
    ext_info = ext_info,
    id_ok = id_ok,
    id_val = id_val,
    dir_ok = dir_ok,
    dir_val = dir_val,
    pub_ok = pub_ok,
    pub_val = pub_val,
    launch_ok = launch_ok,
    launch_val = launch_val,
    inv_ok = inv_ok,
    inv_val = inv_val,
}
"""})
                assert native_apis["status"] == "ok", native_apis
                api_info = native_apis["values"][0]
                expected_os_tag = "v1:macos:" if sys.platform == "darwin" else "v1:linux:"
                assert api_info["api_ver"] == 1, api_info
                assert api_info["info_ok"] is True, api_info
                assert expected_os_tag in api_info["ext_info"] and "pid=" in api_info["ext_info"], api_info
                assert api_info["id_ok"] is False and api_info["id_val"] == "unsupported", api_info
                assert api_info["dir_ok"] is False and api_info["dir_val"] == "unsupported", api_info
                assert api_info["pub_ok"] is False and api_info["pub_val"] == "unsupported", api_info
                assert api_info["launch_ok"] is False and api_info["launch_val"] == "unsupported", api_info
                assert api_info["inv_ok"] is False and api_info["inv_val"] == "unsupported", api_info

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
            assert Path(sc["res"]["executable"]).resolve() == executable.resolve(), sc
            assert Path(sc["decoded"]["mcpServers"]["reaper"]["command"]).resolve() == executable.resolve(), sc
            assert Path(sc["decoded"]["mcpServers"]["reaper"]["env"]["MCP_REAPER_BRIDGE_DIR"]).resolve() == bridge_dir.resolve(), sc

            worker_check = mcp.tool("execute_lua", {"source": """
local src = reaper.GetResourcePath() .. "/Scripts/mcp-reaper/"
local json = assert(loadfile(src .. "mcp_reaper_json.lua"))()
local check = function(c, m) if not c then error(m or "check failed", 0) end end
local bridge_dir = os.getenv("MCP_REAPER_BRIDGE_DIR")
local store = assert(loadfile(src .. "mcp_reaper_runtime_store.lua"))(
    json, check, bridge_dir, ("a"):rep(32), ("b"):rep(32)
)
local worker = assert(loadfile(src .. "mcp_reaper_analysis_worker.lua"))(
    json, check, {}, {
        source_directory = src,
        store = store,
    }
)
return worker._worker_status()
"""})
            assert worker_check["status"] == "ok", worker_check
            ws = worker_check["values"][0]
            assert ws["available"] is True, ws
            assert ws["build"] == VERSION, ws
            try:
                same_worker = Path(ws["path"]).resolve() == executable.resolve()
            except OSError:
                same_worker = False
            if not same_worker:
                assert Path(ws["path"].encode("latin-1").decode("utf-8")).resolve() == executable.resolve(), ws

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
        if os.name != "nt":
            bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with common.launch_resource_host(reaper_exe, resource, project=project, env_extra=env_extra):
            time.sleep(3.0)
            instances = list((bridge_dir / "instances").glob("*.json")) if (bridge_dir / "instances").is_dir() else []
            assert not instances, f"bridge autostarted despite being toggled off: {instances}"


def main():
    default_reaper = (
        r"C:\Program Files\REAPER (x64)\reaper.exe"
        if os.name == "nt"
        else "/Applications/REAPER.app/Contents/MacOS/REAPER"
        if sys.platform == "darwin"
        else "reaper"
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True, help="Path to .ReaperPkg to test.")
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE") or default_reaper)
    args = parser.parse_args()

    if not args.package.is_file():
        parser.exit(2, f"ReaperPkg does not exist: {args.package}\n")
    reaper_candidate = Path(args.reaper)
    reaper_exe = str(reaper_candidate) if reaper_candidate.is_file() else shutil.which(args.reaper)
    if reaper_exe is None:
        parser.exit(2, "REAPER is required. Put it on PATH or pass --reaper PATH.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaperpkg-native-") as tmp:
        scratch = Path(tmp).resolve()
        if os.name != "nt":
            scratch.chmod(0o755)

        res1 = scratch / "profile"
        _extract_reaperpkg(args.package, res1)
        _exercise_active_profile(
            reaper_exe, res1, scratch / "spool1", "reaperpkg-smoke.rpp",
            test_autostart_toggle=True,
        )

        res2 = scratch / "REAPER Profile — тест"
        _extract_reaperpkg(args.package, res2)
        _exercise_active_profile(
            reaper_exe, res2, scratch / "spool2", "unicode-smoke.rpp",
            test_autostart_toggle=False,
        )

    print("ReaperPkg native REAPER test passed (auto-chmod, autostart, actions, show-path, worker, Unicode profile, toggle persistence).")


if __name__ == "__main__":
    main()
