#!/usr/bin/env python3
"""Run the WF-02 disposable native boundary investigation.

The runner builds one small REAPER extension from ``tests/fixtures/native_probe``
against a pinned REAPER Extensions SDK and WDL, installs it only in a temporary
REAPER resource directory, records native audio-hook and hookcommand2 results,
searches the live Lua/provider inventory, and removes the host.

Usage:
    python3 scripts/test-native-boundary.py --sdk SDK_CHECKOUT --reaper REAPER_EXE \
        --case WF.SDK.01 --evidence-dir EVIDENCE_DIR

Exit codes:
    0  matching observed outcome and confirmed cleanup
    1  the probe ran but failed, or cleanup/unload could not be verified
    2  a required prerequisite was missing (SDK, WDL, compiler, host, device, input,
       inventory or a safe disposable resource path)
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests/fixtures/native_probe"
FIXTURE_SOURCE = FIXTURE_DIR / "boundary_probe.cpp"
FIXTURE_PROJECT = FIXTURE_DIR / "fixture.rpp"
PINS_PATH = FIXTURE_DIR / "pins.json"
NATIVE_BOUNDARY_SCHEMA = ROOT / "schemas/planned/workflows/native-boundary.schema.json"

CASES = {
    "WF.SDK.01": {
        "capability": "audio_thread_dsp",
        "hook_name": "Audio_RegHardwareHook/audio_hook_register_t.OnAudioBuffer",
        "probe": "audio",
    },
    "WF.SDK.02": {
        "capability": "native_hook",
        "hook_name": "hookcommand2",
        "probe": "hook",
    },
}

EXIT_PASS = 0
EXIT_FAILED = 1
EXIT_MISSING = 2

DEFAULT_TIMEOUT = 60.0
AUDIO_SECONDS = 1.25
DISABLED_SECONDS = 0.45


def until(check, timeout=DEFAULT_TIMEOUT):
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        value = check()
        if value:
            return value
        time.sleep(0.04)
    raise ProbeFailure(f"Condition did not pass within {timeout}s: {check}")


def wait_for_path(path: Path, process, timeout=DEFAULT_TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        if process.poll() is not None:
            raise ProbeFailure(f"REAPER exited with status {process.returncode} before writing {path.name}.")
        time.sleep(0.02)
    raise ProbeFailure(f"REAPER did not write {path.name} within {timeout} seconds.")


def terminate_host(process):
    """Return a cleanup disposition for either the old raw Popen or OwnedProcess."""
    started = time.monotonic()
    term_sent = kill_sent = False
    try:
        disposition = process.terminate()
    except Exception:
        disposition = None
    if isinstance(disposition, dict):
        return disposition
    if process.poll() is None:
        try:
            process.terminate()
            term_sent = True
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                kill_sent = True
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
    return {
        "scope": "single_process",
        "term_sent": term_sent,
        "kill_sent": kill_sent,
        "exit_code": process.returncode,
        "cleanup": "confirmed" if process.poll() is not None else "failed",
        "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
    }


class MissingPrerequisite(Exception):
    def __init__(self, kind: str, name: str, detail: str):
        super().__init__(f"{kind}: {name}: {detail}")
        self.kind = kind
        self.name = name
        self.detail = detail

    def record(self):
        return {"kind": self.kind, "name": self.name, "state": "missing", "detail": self.detail[:512]}


class ProbeFailure(Exception):
    pass


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = load_module("boundary_reaper_common", ROOT / "scripts/test-reaper.py")
runtime = load_module("boundary_reaper_runtime", ROOT / "scripts/test-runtime.py")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json_text(value), encoding="utf-8")
    os.replace(temporary, path)


def primary_resource_path() -> Path:
    if os.environ.get("REAPER_RESOURCE_DIR"):
        return Path(os.environ["REAPER_RESOURCE_DIR"]).expanduser().resolve()
    if sys.platform == "darwin":
        base = Path.home() / "Library/Application Support/REAPER"
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home())) / "REAPER"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "REAPER"
    return base.resolve()


def safe_evidence_dir(path: Path) -> Path:
    candidate = Path(path).expanduser().resolve()
    if candidate == Path(candidate.anchor):
        raise MissingPrerequisite("isolation", "evidence directory", "Refusing to use a filesystem root.")
    if candidate == Path.home().resolve():
        raise MissingPrerequisite("isolation", "evidence directory", "Refusing to use the home directory.")
    primary = primary_resource_path()
    if candidate == primary or candidate.is_relative_to(primary):
        raise MissingPrerequisite(
            "isolation", "evidence directory",
            "Refusing to write evidence into the primary REAPER resource directory.")
    if candidate.exists() and not candidate.is_dir():
        raise MissingPrerequisite("isolation", "evidence directory", "The evidence path is not a directory.")
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def evidence_file(root: Path, relative: str, data, description: str):
    root = Path(root).resolve()
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ProbeFailure(f"Unsafe evidence path: {relative}")
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise ProbeFailure(f"Evidence path escapes the bundle: {relative}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    elif isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        write_json(path, data)
    return {
        "path": relative_path.as_posix(),
        "sha256": sha256_file(path),
        "description": description[:512] or relative_path.as_posix(),
    }


def copy_evidence(root: Path, source: Path, relative: str, description: str):
    root = Path(root).resolve()
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ProbeFailure(f"Unsafe evidence path: {relative}")
    target = (root / relative_path).resolve()
    if not target.is_relative_to(root):
        raise ProbeFailure(f"Evidence path escapes the bundle: {relative}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    if sha256_file(source) != sha256_file(target):
        raise ProbeFailure(f"Evidence copy changed bytes: {source}")
    return {
        "path": relative_path.as_posix(),
        "sha256": sha256_file(target),
        "description": description[:512] or relative_path.as_posix(),
    }


def schema_evidence(entries, prefix=""):
    result = []
    for item in entries:
        path = item["path"]
        if prefix:
            path = f"{prefix}/{path}"
        result.append({"path": path, "sha256": item["sha256"], "description": item["description"]})
    return result


def target_for(system: str, machine: str, os_name: str):
    machine = machine.lower()
    arm = machine in ("arm64", "aarch64")
    if system == "darwin":
        return "aarch64-apple-darwin" if arm else None
    if system.startswith("linux"):
        return "aarch64-unknown-linux-gnu" if arm else (
            "x86_64-unknown-linux-gnu" if machine in ("x86_64", "amd64") else None)
    if os_name == "nt" or system == "win32":
        return "aarch64-pc-windows-msvc" if arm else "x86_64-pc-windows-msvc"
    return None


def host_target():
    return target_for(sys.platform, platform.machine(), os.name)


def host_family():
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt":
        return "windows"
    return "linux"


def resolve_reaper(value: str) -> Path:
    candidate = Path(value).expanduser()
    if candidate.name.lower() == "reaper.app" and candidate.is_dir():
        candidate = candidate / "Contents/MacOS/REAPER"
    if candidate.is_file():
        return candidate.resolve()
    found = shutil.which(value)
    if found:
        return Path(found).resolve()
    raise MissingPrerequisite("host", "REAPER executable", f"No executable found for {value!r}.")


def find_sdk_root(value: Path):
    candidate = Path(value).expanduser().resolve()
    if (candidate / "reaper_plugin.h").is_file() and (candidate / "reaper_plugin_functions.h").is_file():
        return candidate
    if (candidate / "sdk/reaper_plugin.h").is_file():
        return candidate / "sdk"
    raise MissingPrerequisite(
        "sdk", "REAPER Extensions SDK",
        "Pass a checkout containing sdk/reaper_plugin.h and sdk/reaper_plugin_functions.h.")


def wdl_library_root(checkout: Path):
    checkout = Path(checkout).resolve()
    if (checkout / "swell/swell.h").is_file():
        return checkout
    if (checkout / "WDL/swell/swell.h").is_file():
        return checkout / "WDL"
    raise MissingPrerequisite(
        "sdk", "WDL checkout",
        f"{checkout} does not contain swell/swell.h or WDL/swell/swell.h.")


def find_wdl_root(sdk_root: Path):
    candidates = []
    if os.environ.get("REAPER_WDL"):
        candidates.append(Path(os.environ["REAPER_WDL"]).expanduser())
    candidates.extend([
        sdk_root.parent / "WDL",
        sdk_root.parent.parent / "WDL",
        sdk_root / "WDL",
    ])
    for candidate in candidates:
        candidate = candidate.resolve()
        try:
            wdl_library_root(candidate)
        except MissingPrerequisite:
            continue
        return candidate
    raise MissingPrerequisite(
        "sdk", "WDL checkout",
        "Place WDL beside the SDK checkout or set REAPER_WDL to a checkout containing WDL/swell/swell.h.")


def git_revision(path: Path):
    # Only a checkout rooted at this path owns a revision. Walking up from a
    # plain SDK directory nested inside an unrelated repository (including a
    # repository-local TMPDIR) must not compare against that outer HEAD.
    path = Path(path)
    if not (path / ".git").exists():
        return None
    try:
        result = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def validate_pins(sdk_root: Path, wdl_root: Path, pins=None):
    pins = pins or json.loads(PINS_PATH.read_text(encoding="utf-8"))
    checks = []
    for relative, expected in pins["sdk"]["files"].items():
        path = sdk_root / Path(relative).relative_to("sdk")
        if not path.is_file():
            raise MissingPrerequisite("sdk", relative, f"Pinned SDK file is missing at {path}.")
        actual = sha256_file(path)
        if actual != expected:
            raise MissingPrerequisite(
                "sdk", relative,
                f"SDK file does not match pinned commit {pins['sdk']['commit']}: {actual} != {expected}.")
        checks.append({"path": f"sdk/{path.relative_to(sdk_root).as_posix()}", "sha256": actual})
    for relative, expected in pins["wdl"]["files"].items():
        candidate = wdl_root / Path(relative).relative_to("WDL")
        if not candidate.is_file():
            candidate = wdl_root / relative
        if not candidate.is_file():
            raise MissingPrerequisite("sdk", relative, f"Pinned WDL file is missing at {candidate}.")
        actual = sha256_file(candidate)
        if actual != expected:
            raise MissingPrerequisite(
                "sdk", relative,
                f"WDL file does not match pinned commit {pins['wdl']['commit']}: {actual} != {expected}.")
        checks.append({"path": relative, "sha256": actual})

    sdk_git = git_revision(sdk_root)
    if sdk_git is not None and sdk_git != pins["sdk"]["commit"]:
        raise MissingPrerequisite(
            "sdk", "SDK revision",
            f"SDK HEAD {sdk_git} is not pinned commit {pins['sdk']['commit']}.")
    wdl_git = git_revision(wdl_root)
    if wdl_git is not None and wdl_git != pins["wdl"]["commit"]:
        raise MissingPrerequisite(
            "sdk", "WDL revision",
            f"WDL HEAD {wdl_git} is not pinned commit {pins['wdl']['commit']}.")

    return {
        "sdk_commit": sdk_git or pins["sdk"]["commit"],
        "wdl_commit": wdl_git or pins["wdl"]["commit"],
        "pinned_sdk_commit": pins["sdk"]["commit"],
        "pinned_wdl_commit": pins["wdl"]["commit"],
        "files": checks,
        "sdk_revision": f"reaper-sdk@{sdk_git or pins['sdk']['commit']};WDL@{wdl_git or pins['wdl']['commit']}",
        "sdk_root": str(sdk_root),
        "wdl_root": str(wdl_root),
    }


def compiler_and_arguments(family: str):
    if family == "windows":
        found = shutil.which("cl") or shutil.which("clang-cl")
        if found:
            return found, "msvc"
        found = shutil.which("clang++")
        if found:
            return found, "clang"
        raise MissingPrerequisite("sdk", "C++ compiler", "Install MSVC cl or clang++ for the native target.")
    found = shutil.which("clang++") or shutil.which("c++") or shutil.which("g++")
    if not found:
        raise MissingPrerequisite("sdk", "C++ compiler", "Install clang++ or another C++17 compiler.")
    return found, "clang"


def extension_suffix(family: str):
    if family == "windows":
        return ".dll"
    if family == "macos":
        return ".dylib"
    return ".so"


def build_command(compiler: str, compiler_kind: str, family: str, target: str,
                  sdk_root: Path, wdl_root: Path, build_dir: Path):
    binary = build_dir / ("reaper_mcp_native_boundary" + extension_suffix(family))
    source = FIXTURE_SOURCE
    if compiler_kind == "msvc":
        command = [
            compiler, "/nologo", "/std:c++17", "/EHsc", "/O2", "/LD",
            f"/I{sdk_root}", f"/I{wdl_root}", str(source), "/link", f"/OUT:{binary}",
        ]
    elif family == "macos":
        command = [
            compiler, "-std=c++17", "-O2", "-fPIC", "-fvisibility=hidden",
            "-dynamiclib", "-undefined", "dynamic_lookup",
            "-I", str(sdk_root), "-I", str(wdl_root), str(source), "-o", str(binary),
        ]
        if target.startswith("aarch64-"):
            command[1:1] = ["-arch", "arm64"]
        elif target.startswith("x86_64-"):
            command[1:1] = ["-arch", "x86_64"]
    else:
        command = [
            compiler, "-std=c++17", "-O2", "-fPIC", "-shared", "-fvisibility=hidden",
            "-I", str(sdk_root), "-I", str(wdl_root), str(source), "-o", str(binary),
        ]
    return command, binary


def materialize_include_layout(build_dir: Path, sdk_root: Path, wdl_root: Path):
    """The SDK header includes ``../WDL/swell/swell.h`` by relative path.

    The WDL repository contains its headers in a nested ``WDL`` directory, so a
    checkout beside the SDK is not always in the layout that an unmodified SDK
    header expects.  Build against a private compatibility layout in the build
    directory instead of changing either checkout.
    """
    staging = build_dir / "include"
    staging_sdk = staging / "sdk"
    staging_wdl = staging / "WDL"
    staging_sdk.mkdir(parents=True)
    for header in ("reaper_plugin.h", "reaper_plugin_functions.h", "reaper_plugin_fx_embed.h"):
        source = sdk_root / header
        if source.is_file():
            try:
                os.symlink(source, staging_sdk / header)
            except OSError:
                shutil.copy2(source, staging_sdk / header)
    library = wdl_library_root(wdl_root)
    try:
        os.symlink(library, staging_wdl, target_is_directory=True)
    except OSError:
        shutil.copytree(library, staging_wdl)
    return staging_sdk, staging_wdl


def build_fixture(evidence_root: Path, sdk_root: Path, wdl_root: Path, target: str):
    family = host_family()
    compiler, compiler_kind = compiler_and_arguments(family)
    holder = tempfile.TemporaryDirectory(prefix="mcp-reaper-boundary-build-")
    build_dir = Path(holder.name)
    try:
        include_sdk, include_wdl = materialize_include_layout(build_dir, sdk_root, wdl_root)
        command, binary = build_command(compiler, compiler_kind, family, target,
                                        include_sdk, include_wdl, build_dir)
        try:
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired as error:
            output = (error.stdout or "") + (error.stderr or "")
            evidence_file(evidence_root, "build.log",
                          f"$ {' '.join(map(str, command))}\n{output}\nBuild timed out.\n",
                          "Native fixture build command and timeout")
            raise ProbeFailure("The native fixture build timed out.")
        log = (f"$ {' '.join(map(str, command))}\n"
               f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}\n")
        evidence_file(evidence_root, "build.log", log, "Native fixture compiler and linker command")
        if result.returncode != 0 or not binary.is_file():
            raise ProbeFailure("The native fixture build failed. See build.log.")
        digest = sha256_file(binary)
        package = {
            "binary": binary.name,
            "bytes": binary.stat().st_size,
            "sha256": digest,
            "compiler": compiler,
            "compiler_kind": compiler_kind,
            "target": target,
            "command": [str(item) for item in command],
        }
        evidence_file(evidence_root, "package.json", package, "Built native fixture package identity")
        evidence_file(evidence_root, "package.sha256", f"{digest}  {binary.name}\n",
                      "Native fixture binary SHA-256")
        return {
            "path": binary,
            "name": binary.name,
            "sha256": digest,
            "bytes": binary.stat().st_size,
            "package": package,
            "holder": holder,
        }
    except Exception:
        holder.cleanup()
        raise


def active_target(mcp):
    instance = until(lambda: runtime.only_instance(mcp), DEFAULT_TIMEOUT)
    base = {"instance_id": instance["instance_id"]}
    projects = mcp.tool("list_projects", {"target": base})["projects"]
    active = next((project for project in projects if project["active"]), None)
    if active is None:
        raise ProbeFailure("REAPER did not report an active project.")
    return {**base, "project_id": active["project_id"]}, instance


def run_lua(mcp, target, source: str, arguments=None):
    options = {} if arguments is None else {"args": arguments}
    return runtime.execute(mcp, target, source, **options)["values"]


def lua_string(mcp, target, source: str):
    values = run_lua(mcp, target, source)
    if not values or values[0].get("type") != "string":
        raise ProbeFailure(f"Expected a Lua string result: {values!r}")
    return values[0]["value"]


def lua_integer(mcp, target, source: str):
    values = run_lua(mcp, target, source)
    if not values or values[0].get("type") != "integer":
        raise ProbeFailure(f"Expected a Lua integer result: {values!r}")
    return int(values[0]["value"])


def probe_snapshot(mcp, target):
    text = lua_string(mcp, target, """
        local snapshot = reaper.MCPBoundarySnapshot
        if type(snapshot) ~= 'function' then return nil end
        local value = snapshot()
        if type(value) ~= 'string' then return nil end
        return value
    """)
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise ProbeFailure(f"The native probe returned invalid JSON: {error}") from error


def probe_control(mcp, target, operation: int):
    value = lua_integer(mcp, target, """
        local control = reaper.MCPBoundaryControl
        if type(control) ~= 'function' then return -1 end
        return control(args[1])
    """.replace("args[1]", str(int(operation))))
    return value


def resource_identity(mcp, target):
    values = run_lua(mcp, target, """
        local resource = reaper.GetResourcePath and reaper.GetResourcePath() or ''
        local ini = reaper.get_ini_file and reaper.get_ini_file() or ''
        return resource, ini
    """)
    return {
        "resource_path": values[0].get("value") if len(values) > 0 else "",
        "ini_path": values[1].get("value") if len(values) > 1 else "",
    }


def audio_device(mcp, target):
    values = run_lua(mcp, target, """
        local function info(attribute)
            local ok, present, text = pcall(reaper.GetAudioDeviceInfo, attribute, '')
            if not ok then return false, '' end
            return present and true or false, type(text) == 'string' and text or ''
        end
        local mode_ok, mode = info('MODE')
        local srate_ok, srate = info('SRATE')
        local bsize_ok, bsize = info('BSIZE')
        local in_ok, ident_in = info('IDENT_IN')
        local out_ok, ident_out = info('IDENT_OUT')
        return mode_ok, mode, srate_ok, srate, bsize_ok, bsize, in_ok, ident_in, out_ok, ident_out
    """)
    def text(index):
        if index >= len(values):
            return ""
        item = values[index]
        return item.get("value", "") if isinstance(item, dict) else ""
    def boolean(index):
        if index >= len(values):
            return False
        item = values[index]
        return item.get("type") == "boolean" and item.get("value") is True
    result = {
        "mode_ok": boolean(0), "mode": text(1),
        "srate_ok": boolean(2), "srate": text(3),
        "bsize_ok": boolean(4), "bsize": text(5),
        "ident_in_ok": boolean(6), "ident_in": text(7),
        "ident_out_ok": boolean(8), "ident_out": text(9),
    }
    if not result["mode_ok"] or not result["mode"].strip():
        raise MissingPrerequisite(
            "audio_device", "open audio device",
            "REAPER GetAudioDeviceInfo('MODE') did not report an open audio device in the disposable profile.")
    return result


def transport(mcp, target, action: str):
    if action == "play":
        return run_lua(mcp, target, """
            reaper.SetEditCurPos(0, false, false)
            reaper.Main_OnCommand(1007, 0)
            return reaper.GetPlayPosition(), reaper.GetPlayState()
        """)
    if action == "stop":
        values = run_lua(mcp, target, """
            reaper.Main_OnCommand(1008, 0)
            local state = reaper.GetPlayState()
            if state ~= 0 then
                reaper.Main_OnCommand(1016, 0)
                state = reaper.GetPlayState()
            end
            return reaper.GetPlayPosition(), state
        """)
        if len(values) > 1 and not (values[1].get("type") == "integer" and int(values[1]["value"]) == 0):
            raise ProbeFailure(f"REAPER transport did not stop: {values!r}")
        return values
    raise AssertionError(action)


def play_position(mcp, target):
    values = run_lua(mcp, target, "return reaper.GetPlayPosition()")
    if not values or values[0].get("type") != "float":
        raise ProbeFailure(f"Unexpected play position result: {values!r}")
    return struct.unpack(">d", bytes.fromhex(values[0]["value"]))[0]


def observe_audio(mcp, target, root: Path):
    snapshot = probe_snapshot(mcp, target)
    if not snapshot.get("audio_api_available"):
        raise MissingPrerequisite(
            "sdk", "Audio_RegHardwareHook",
            "The pinned SDK extension loaded but REAPER did not provide Audio_RegHardwareHook.")
    device_initial = None
    device_error = None
    try:
        device_initial = audio_device(mcp, target)
    except MissingPrerequisite as error:
        device_error = error

    # Starting transport opens the audio device in some disposable profiles.  Enable
    # the hardware hook only after the device has had a chance to start.
    play_values = transport(mcp, target, "play")
    playing = bool(play_values and play_values[1].get("type") == "integer"
                   and int(play_values[1]["value"]) != 0)
    time.sleep(0.4)
    device = device_initial
    if device is None:
        try:
            device = audio_device(mcp, target)
            device_error = None
        except MissingPrerequisite as error:
            device_error = error

    before_registration = probe_snapshot(mcp, target)
    enabled = probe_control(mcp, target, 1)
    if enabled not in (1, 2):
        try:
            transport(mcp, target, "stop")
        except Exception:
            pass
        if device_error is not None:
            raise device_error
        raise ProbeFailure(f"Audio_RegHardwareHook enable failed with control result {enabled}.")
    before = probe_snapshot(mcp, target)
    if not before.get("audio_registered") or not before.get("audio_enabled"):
        try:
            transport(mcp, target, "stop")
        except Exception:
            pass
        if probe_snapshot(mcp, target).get("audio_registered"):
            probe_control(mcp, target, 2)
        raise ProbeFailure("The audio hook did not remain enabled after registration.")
    position_at_enable = play_position(mcp, target)

    try:
        time.sleep(AUDIO_SECONDS)
        position_before_stop = play_position(mcp, target)
        transport(mcp, target, "stop")
        time.sleep(0.15)
        after = probe_snapshot(mcp, target)
    finally:
        try:
            transport(mcp, target, "stop")
        except Exception:
            pass
        if probe_snapshot(mcp, target).get("audio_registered"):
            probe_control(mcp, target, 2)

    if device is None:
        try:
            device = audio_device(mcp, target)
            device_error = None
        except MissingPrerequisite as error:
            device_error = error
    device_observation = {
        "initial": device_initial,
        "final": device,
        "error": str(device_error) if device_error is not None else None,
        "transport_started": playing,
    }
    evidence_file(root, "audio-device.json", device_observation,
                  "Audio device before/after opening the transport")

    position_seconds = position_before_stop - position_at_enable
    # The native frame total is compared to the project-time advance while the
    # hardware hook was enabled, not to the host's total process uptime.

    pre_delta = int(after["pre_blocks"]) - int(before["pre_blocks"])
    post_delta = int(after["post_blocks"]) - int(before["post_blocks"])
    pre_frames = int(after["pre_frames"]) - int(before["pre_frames"])
    post_frames = int(after["post_frames"]) - int(before["post_frames"])
    if device is None and pre_delta == 0:
        raise device_error or MissingPrerequisite(
            "audio_device", "open audio device",
            "REAPER did not open an audio device and the native hook observed no blocks.")
    srate = int(after["srate_milli"]) / 1000.0
    observed_seconds = pre_frames / srate if srate > 0 else 0.0
    max_frames = int(after["max_frames"])
    thread_ok = (
        after.get("callback_thread") == "audio"
        and int(after.get("audio_thread", "0")) != int(after.get("main_thread", "0"))
        and int(after.get("pre_thread", "0")) == int(after.get("post_thread", "0"))
        and int(after.get("audio_thread_changes", 0)) == 0
    )
    blocks_ok = pre_delta > 0 and post_delta > 0 and abs(pre_delta - post_delta) <= 2
    frames_ok = abs(pre_frames - post_frames) <= max(2 * max_frames, 1)
    duration_ok = (observed_seconds >= 0.25 and position_seconds > 0.0
                   and abs(observed_seconds - position_seconds) <= max(0.15, position_seconds * 0.30))

    disabled_start = probe_snapshot(mcp, target)
    registration_ok = (
        int(before["audio_register_success"]) > int(before_registration["audio_register_success"])
        and int(disabled_start["audio_deregister_success"]) > int(before["audio_deregister_success"])
    )
    time.sleep(DISABLED_SECONDS)
    disabled_end = probe_snapshot(mcp, target)
    disabled_ok = (
        not disabled_start.get("audio_registered")
        and not disabled_start.get("audio_enabled")
        and int(disabled_end["pre_blocks"]) == int(disabled_start["pre_blocks"])
        and int(disabled_end["post_blocks"]) == int(disabled_start["post_blocks"])
        and int(disabled_end["pre_frames"]) == int(disabled_start["pre_frames"])
        and int(disabled_end["post_frames"]) == int(disabled_start["post_frames"])
    )

    evidence_file(root, "audio-before-registration.json", before_registration,
                  "Audio hook counters before registration")
    evidence_file(root, "audio-before.json", before, "Audio hook counters after registration")
    evidence_file(root, "audio-after.json", after, "Audio hook counters after playback")
    evidence_file(root, "audio-disabled-start.json", disabled_start, "Counters after explicit audio-hook deregistration")
    evidence_file(root, "audio-disabled-end.json", disabled_end, "Counters after the disabled interval")
    result = {
        "device": device_observation,
        "before": before,
        "after": after,
        "disabled_start": disabled_start,
        "disabled_end": disabled_end,
        "pre_delta": pre_delta,
        "post_delta": post_delta,
        "pre_frames": pre_frames,
        "post_frames": post_frames,
        "srate": srate,
        "observed_seconds": observed_seconds,
        "position_seconds": position_seconds,
        "thread_ok": thread_ok,
        "blocks_ok": blocks_ok,
        "frames_ok": frames_ok,
        "duration_ok": duration_ok,
        "registration_ok": registration_ok,
        "disabled_ok": disabled_ok,
        "passed": all((thread_ok, blocks_ok, frames_ok, duration_ok, registration_ok, disabled_ok)),
    }
    evidence_file(root, "audio-observation.json", result, "Audio-thread callback oracle comparison")
    return result


def observe_hook(mcp, target, root: Path):
    snapshot = probe_snapshot(mcp, target)
    if not snapshot.get("hookcommand2_registered") or int(snapshot.get("hook_register_success", 0)) < 1:
        raise ProbeFailure("Passive hookcommand2 did not register at extension load.")
    evidence_file(root, "hook-loaded.json", snapshot, "hookcommand2 registration snapshot")

    command = int(snapshot.get("action_command", 0))
    if command <= 0:
        raise ProbeFailure("The fixture action was not registered, so the hook filter has no command.")

    # A generated Main_OnCommand is never used as evidence for this case.  On some
    # REAPER builds it enters hookcommand2 as well, so treating it as a negative or
    # positive control would be misleading.  An operator may explicitly bind the
    # fixture action and set MCP_REAPER_BOUNDARY_PHYSICAL_SECONDS to open a real
    # physical-input observation window.
    try:
        physical_wait = float(os.environ.get("MCP_REAPER_BOUNDARY_PHYSICAL_SECONDS", "0") or 0)
    except ValueError:
        physical_wait = 0.0
    after_wait = snapshot
    if physical_wait > 0:
        print(f"WF.SDK.02: waiting up to {min(physical_wait, 60):g}s for physical key/MIDI input "
              f"on fixture action {command}.", file=sys.stderr)
        deadline = time.monotonic() + min(physical_wait, 60.0)
        while time.monotonic() < deadline:
            after_wait = probe_snapshot(mcp, target)
            if int(after_wait.get("hook_calls", 0)) > int(snapshot.get("hook_calls", 0)):
                break
            time.sleep(0.1)
    physical_input_observed = (
        int(after_wait.get("hook_calls", 0)) > int(snapshot.get("hook_calls", 0)))
    evidence_file(root, "hook-physical-window.json", after_wait,
                  "Physical-input observation window; no generated action is used")

    unregistered = probe_control(mcp, target, 5)
    after_unregister = probe_snapshot(mcp, target)
    if unregistered not in (1, 2) or after_unregister.get("hookcommand2_registered"):
        raise ProbeFailure(f"hookcommand2 did not deregister cleanly: control={unregistered}.")

    post_deregister_stopped = None
    after_post_window = after_unregister
    if physical_wait > 0 and physical_input_observed:
        print(f"WF.SDK.02: hookcommand2 is deregistered. Repeat the physical input on "
              f"action {command} to verify counters stay stopped.", file=sys.stderr)
        deadline = time.monotonic() + min(physical_wait, 60.0)
        while time.monotonic() < deadline:
            after_post_window = probe_snapshot(mcp, target)
            if int(after_post_window.get("hook_calls", 0)) != int(after_unregister.get("hook_calls", 0)):
                break
            time.sleep(0.1)
        post_deregister_stopped = (
            int(after_post_window.get("hook_calls", 0)) == int(after_unregister.get("hook_calls", 0))
            and int(after_post_window.get("hook_fixture_calls", 0))
            == int(after_unregister.get("hook_fixture_calls", 0)))
        evidence_file(root, "hook-post-deregister-window.json", after_post_window,
                      "Physical input repeated after hookcommand2 deregistration")

    re_registered = probe_control(mcp, target, 4)
    after_register = probe_snapshot(mcp, target)
    if re_registered not in (1, 2) or not after_register.get("hookcommand2_registered"):
        raise ProbeFailure(f"hookcommand2 did not re-register: control={re_registered}.")
    final_unregister = probe_control(mcp, target, 5)
    after_final = probe_snapshot(mcp, target)

    evidence_file(root, "hook-after-unregister.json", after_unregister,
                  "hookcommand2 deregistration state")
    evidence_file(root, "hook-reregistered.json", after_register,
                  "hookcommand2 re-registration before final deregistration")
    evidence_file(root, "hook-final.json", after_final,
                  "hookcommand2 final deregistration state")

    result = {
        "loaded": snapshot,
        "physical_window": after_wait,
        "unregistered": unregistered,
        "after_unregister": after_unregister,
        "re_registered": re_registered,
        "after_register": after_register,
        "final_unregister": final_unregister,
        "after_final": after_final,
        "physical_command": command,
        "physical_input_observed": physical_input_observed,
        "generated_action_used": False,
        "post_deregister_stopped": post_deregister_stopped,
        "registration_ok": True,
        "deregistration_ok": (
            not after_unregister.get("hookcommand2_registered")
            and int(after_unregister.get("hook_unregister_calls", 0)) >= 1
            and not after_final.get("hookcommand2_registered")
        ),
    }
    evidence_file(root, "hook-observation.json", result,
                  "Passive hookcommand2 registration and deregistration result")
    return result


def inventory_search(mcp, target, root: Path):
    try:
        refreshed = mcp.tool("refresh_api_inventory", {})
        revision = refreshed["revision"]
    except Exception as error:
        return {"available": False, "error": f"refresh_api_inventory failed: {error}"}

    try:
        history = mcp.tool("list_api_inventory_history", {"limit": 100})
        item = next((entry for entry in history.get("entries", []) if entry.get("revision") == revision), None)
        if item is None:
            return {"available": False, "revision": revision, "error": "The current revision is absent from retained history."}
        artifact_path = Path(item["artifact_path"])
        if not artifact_path.is_file():
            return {"available": False, "revision": revision, "error": "The retained inventory artifact is unreadable."}
        artifact_sha = sha256_file(artifact_path)
        artifact_bytes = artifact_path.stat().st_size
        copied = copy_evidence(root, artifact_path, "inventory-artifact.json",
                               "Immutable REAPER Lua/provider inventory artifact")
    except Exception as error:
        return {"available": False, "revision": revision, "error": f"inventory artifact failed: {error}"}

    try:
        profile = mcp.tool("get_api_qualification_profile", {"expected_revision": revision})
    except Exception as error:
        profile = {"error": str(error)}
    evidence_file(root, "profile.json", profile, "Installed REAPER Lua/provider qualification profile")

    terms = ["GetAudioDeviceInfo", "Audio_RegHardwareHook", "audio_hook_register_t",
             "OnAudioBuffer", "hookcommand2", "plugin_register", "HookCommand"]
    searches = []
    search_error = None
    for term in terms:
        row = {"term": term}
        for tool, key in (("search_apis", "api"), ("search_extensions", "extension"),
                          ("search_actions", "action")):
            try:
                response = mcp.tool(tool, {"query": term, "limit": 25,
                                           "expected_revision": revision})
                row[f"{key}_total"] = response.get("total", 0)
                row[f"{key}_entries"] = response.get("entries", [])[:25]
            except Exception as error:
                row[f"{key}_error"] = str(error)
                search_error = search_error or f"{tool}({term}) failed: {error}"
        searches.append(row)

    lua_exists = {}
    try:
        values = run_lua(mcp, target, """
            local names = {'GetAudioDeviceInfo', 'Audio_RegHardwareHook', 'OnAudioBuffer',
                           'hookcommand2', 'plugin_register'}
            local result = {}
            for index, name in ipairs(names) do
                result[index] = reaper.APIExists(name)
            end
            return table.unpack(result)
        """)
        names = ["GetAudioDeviceInfo", "Audio_RegHardwareHook", "OnAudioBuffer",
                 "hookcommand2", "plugin_register"]
        for index, name in enumerate(names):
            if index < len(values) and values[index].get("type") == "boolean":
                lua_exists[name] = values[index].get("value")
            else:
                lua_exists[name] = None
    except Exception as error:
        search_error = search_error or f"APIExists probe failed: {error}"

    control_found = (
        lua_exists.get("GetAudioDeviceInfo") is True
        or any(row.get("api_total", 0) > 0 for row in searches if row["term"] == "GetAudioDeviceInfo")
    )
    candidate_terms = ["Audio_RegHardwareHook", "audio_hook_register_t", "OnAudioBuffer",
                       "hookcommand2", "HookCommand"]
    lua_candidates = []
    for row in searches:
        if row["term"] not in candidate_terms:
            continue
        if row.get("api_total", 0) > 0 or row.get("extension_total", 0) > 0:
            lua_candidates.append(row)
    for term in candidate_terms:
        if lua_exists.get(term) is True:
            lua_candidates.append({"term": term, "api_exists": True})

    report = {
        "available": True,
        "revision": revision,
        "artifact": copied,
        "artifact_sha256": artifact_sha,
        "artifact_bytes": artifact_bytes,
        "profile": profile,
        "searches": searches,
        "api_exists": lua_exists,
        "control_found": control_found,
        "search_complete": control_found and search_error is None,
        "search_error": search_error,
        "lua_candidates": lua_candidates,
    }
    evidence_file(root, "lua-inventory-search.json", report,
                  "Concrete searches of the recorded callable Lua and provider surface")
    return report


@contextmanager
def boundary_host(reaper: Path, root: Path, spool: Path, binary: Path, probe_dir: Path):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    profile = common.prepare_profile(root)
    plugins = root / "UserPlugins"
    plugins.mkdir(mode=0o700, exist_ok=True)
    shutil.copy2(binary, plugins / binary.name)
    if not (plugins / binary.name).is_file():
        raise ProbeFailure("The built fixture was not installed into the disposable UserPlugins directory.")
    project = root / common.PROJECT_NAME
    shutil.copyfile(FIXTURE_PROJECT, project)
    startup = root / "start-boundary.lua"
    startup_error = root / "startup-error"
    readiness = root / "ready"
    paths = ", ".join(json.dumps(str(path), ensure_ascii=False) for path in (
        ROOT / "bridge/mcp_reaper_bridge.lua", ROOT / "tests/fixtures/reaper_probe.lua"))
    startup.write_text(f"""
        for _, script in ipairs({{{paths}}}) do
            local ok, problem = xpcall(dofile, debug.traceback, script)
            if not ok then
                local report = assert(io.open({json.dumps(str(startup_error), ensure_ascii=False)}, "w"))
                report:write(problem)
                report:close()
                return
            end
        end
    """, encoding="utf-8")
    env = {
        **os.environ,
        "MCP_REAPER_BRIDGE_DIR": str(spool),
        "MCP_REAPER_PROBE_DIR": str(root),
        "MCP_BOUNDARY_PROBE_DIR": str(probe_dir),
    }
    args = [str(reaper), "-newinst", "-nosplash", "-ignoreerrors", "-splashlog", str(root / "startup.log"),
            "-cfgfile", str(profile), str(project), str(startup)]
    last_error = None
    for attempt in (1, 2):
        readiness.unlink(missing_ok=True)
        startup_error.unlink(missing_ok=True)
        (root / "startup.log").unlink(missing_ok=True)
        log = root / f"reaper-{attempt}.log"
        try:
            with log.open("wb") as output:
                with common.run_process(args, cwd=root, env=env, stdout=output,
                                        stderr=subprocess.STDOUT) as process:
                    try:
                        wait_for_path(readiness, process)
                    except ProbeFailure as error:
                        last_error = error
                        if startup_error.exists():
                            raise
                        if attempt < 2:
                            time.sleep(0.75)
                            # A failed launch may leave a private spool fragment.
                            shutil.rmtree(spool, ignore_errors=True)
                            spool.mkdir(mode=0o700, parents=True, exist_ok=True)
                            continue
                        raise
                    yield process
                    return
        finally:
            if not readiness.exists():
                if startup_error.exists():
                    print(startup_error.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
                startup_log = root / "startup.log"
                if startup_log.exists():
                    print("\n".join(startup_log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]),
                          file=sys.stderr)
                if log.exists():
                    print(log.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
    if last_error is not None:
        raise last_error


def verify_isolated_paths(target, root: Path):
    identity = resource_identity(target[0], target[1])
    root = root.resolve()
    for key in ("resource_path", "ini_path"):
        value = identity.get(key, "")
        if not value:
            raise ProbeFailure(f"REAPER did not report {key}.")
        candidate = Path(value).expanduser().resolve()
        if not candidate.is_relative_to(root):
            raise ProbeFailure(
                f"REAPER {key} {candidate} is outside the disposable resource path {root}; refusing to run the probe.")
    return identity


def quit_and_verify_unload(mcp, target, process, evidence_root: Path, probe_dir: Path,
                           expected_audio: bool):
    try:
        run_lua(mcp, target, "reaper.Main_SaveProject(0, false)")
    except Exception:
        pass
    try:
        run_lua(mcp, target, "reaper.Main_OnCommand(40004, 0)")
    except Exception:
        pass
    deadline = time.monotonic() + DEFAULT_TIMEOUT
    while time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.05)
    exited = process.poll() is not None
    unload_path = probe_dir / "unload.json"
    unload = None
    if unload_path.is_file():
        try:
            unload = json.loads(unload_path.read_text(encoding="utf-8"))
        except Exception as error:
            raise ProbeFailure(f"The unload evidence is invalid JSON: {error}") from error
    cleanup = terminate_host(process)
    if unload is not None:
        evidence_file(evidence_root, "unload.json", unload, "Extension unload snapshot written outside the audio thread")
    result = {
        "requested_quit": True,
        "host_exited": exited,
        "exit_code": process.returncode,
        "unload_written": unload is not None,
        "cleanup": cleanup,
    }
    if unload is not None:
        result["unload"] = {
            "load_calls": unload.get("load_calls"),
            "unload_calls": unload.get("unload_calls"),
            "audio_registered": unload.get("audio_registered"),
            "hookcommand2_registered": unload.get("hookcommand2_registered"),
            "audio_deregister_success": unload.get("audio_deregister_success"),
            "hook_unregister_calls": unload.get("hook_unregister_calls"),
            "hook_unregister_success": unload.get("hook_unregister_success"),
        }
    evidence_file(evidence_root, "cleanup.json", result, "Host exit and cleanup result")
    if not exited:
        raise ProbeFailure("REAPER did not exit after the quit action, so extension unload was not observed.")
    if unload is None:
        raise ProbeFailure("The extension did not write unload.json; unload deregistration is unverified.")
    if int(unload.get("unload_calls", 0)) < 1:
        raise ProbeFailure("The extension unload entry point was not called.")
    if unload.get("audio_registered") or unload.get("hookcommand2_registered"):
        raise ProbeFailure("The extension still reported a registered native hook at unload.")
    if expected_audio and int(unload.get("audio_deregister_success", 0)) < 1:
        raise ProbeFailure("The explicit audio-hook deregistration was not observed.")
    if int(unload.get("hook_unregister_calls", 0)) < 1:
        raise ProbeFailure("The explicit hookcommand2 deregistration was not requested.")
    if cleanup.get("cleanup") != "confirmed":
        raise ProbeFailure(f"Cleanup was not confirmed: {cleanup}")
    return result


def run_session(case_id: str, reaper: Path, binary_path: Path, session_root: Path,
                spool: Path, proxy_binary: Path, probe_dir: Path,
                collect_inventory: bool):
    evidence_root = probe_dir.parent / "evidence"
    session = {
        "cleanup": None,
        "inventory": None,
        "inventory_error": None,
        "probe": None,
        "audio": None,
        "hook": None,
        "missing": None,
        "error": None,
        "cleanup_error": None,
        "traceback": None,
    }
    process = None
    try:
        with boundary_host(reaper, session_root, spool, binary_path, probe_dir) as process:
            with runtime.client(proxy_binary, spool) as mcp:
                try:
                    target, instance = active_target(mcp)
                    identity = verify_isolated_paths((mcp, target), session_root)
                    evidence_file(evidence_root, "resource-identity.json", identity,
                                  "Disposable REAPER resource and INI paths")
                    snapshot = probe_snapshot(mcp, target)
                    evidence_file(evidence_root, "load.json", snapshot,
                                  "Extension load snapshot")
                    if case_id == "WF.SDK.01":
                        session["audio"] = observe_audio(mcp, target, evidence_root)
                    else:
                        session["hook"] = observe_hook(mcp, target, evidence_root)
                except MissingPrerequisite as error:
                    session["missing"] = error.record()
                    session["error"] = str(error)
                except Exception as error:
                    session["error"] = f"{type(error).__name__}: {error}"
                    session["traceback"] = traceback.format_exc()
                try:
                    if collect_inventory:
                        session["inventory"] = inventory_search(mcp, target, evidence_root)
                except Exception as error:
                    session["inventory_error"] = f"{type(error).__name__}: {error}"
                try:
                    session["cleanup"] = quit_and_verify_unload(
                        mcp, target, process, evidence_root, probe_dir,
                        expected_audio=(case_id == "WF.SDK.01" and session.get("audio") is not None))
                except Exception as error:
                    session["cleanup_error"] = f"{type(error).__name__}: {error}"
    finally:
        if process is not None and session["cleanup"] is None:
            session["cleanup"] = terminate_host(process)
            try:
                evidence_file(evidence_root, "cleanup.json", session["cleanup"],
                              "Fallback cleanup disposition after an interrupted session")
            except Exception:
                pass
    return session


def boundary_profile_id(target: str, inventory):
    base = os.environ.get("MCP_REAPER_PROFILE_ID")
    if base:
        return base
    digest = sha256_text(json.dumps({
        "target": target,
        "inventory": inventory.get("artifact_sha256") if inventory else None,
        "host": platform.platform(),
    }, sort_keys=True))[:16]
    return f"private-{target}-{digest}"


def cleanup_confirmed(session):
    value = (session or {}).get("cleanup")
    if isinstance(value, str):
        return value == "confirmed"
    if not isinstance(value, dict):
        return False
    inner = value.get("cleanup")
    if isinstance(inner, dict):
        return inner.get("cleanup") == "confirmed"
    return inner == "confirmed"


def decide_investigation(case_id: str, session, inventory):
    if not inventory or not inventory.get("available") or not inventory.get("search_complete"):
        return "inconclusive", EXIT_MISSING
    if case_id == "WF.SDK.01":
        audio = session.get("audio") or {}
        if not audio.get("passed"):
            return "inconclusive", EXIT_FAILED
        if inventory.get("lua_candidates"):
            return "inconclusive", EXIT_MISSING
        return "sdk_only", EXIT_PASS
    hook = session.get("hook") or {}
    if hook.get("physical_input_observed"):
        if inventory.get("lua_candidates"):
            return "inconclusive", EXIT_MISSING
        if not hook.get("registration_ok") or not hook.get("deregistration_ok"):
            return "inconclusive", EXIT_FAILED
        if hook.get("post_deregister_stopped") is None:
            return "inconclusive", EXIT_MISSING
        if hook.get("post_deregister_stopped") is False:
            return "inconclusive", EXIT_FAILED
        return "sdk_only", EXIT_PASS
    return "inconclusive", EXIT_MISSING


def validate_boundary_record(record):
    required = ["version", "case_id", "profile_id", "capability", "hook_name", "sdk_revision",
                "lua_inventory_sha256", "investigation", "callback_thread", "evidence", "limitations"]
    for key in required:
        if key not in record:
            raise AssertionError(f"missing boundary field {key}")
    assert record["version"] == 1
    assert record["case_id"] in CASES
    assert record["capability"] in ("audio_thread_dsp", "native_hook")
    assert record["investigation"] in (
        "uninvestigated", "sdk_only", "lua_route_observed", "absent_from_profile", "inconclusive")
    assert record["callback_thread"] in ("unknown", "audio", "main", "other")
    assert isinstance(record["limitations"], str) and 1 <= len(record["limitations"]) <= 1024
    assert len(record["evidence"]) <= 32
    if record["investigation"] in ("sdk_only", "lua_route_observed", "absent_from_profile"):
        assert record["evidence"], "these outcomes require evidence"
    for item in record["evidence"]:
        assert set(item) == {"path", "sha256", "description"}, item
        assert not item["path"].startswith("/") and ".." not in Path(item["path"]).parts
        assert len(item["sha256"]) == 64 and all(character in "0123456789abcdef" for character in item["sha256"])
    assert len(record["lua_inventory_sha256"]) == 64
    return record


def make_boundary_record(case_id, profile_id, sdk_revision, inventory, session,
                         investigation, callback_thread, evidence, limitations):
    case = CASES[case_id]
    record = {
        "version": 1,
        "case_id": case_id,
        "profile_id": profile_id,
        "capability": case["capability"],
        "hook_name": case["hook_name"],
        "sdk_revision": sdk_revision[:160],
        "lua_inventory_sha256": inventory["artifact_sha256"],
        "investigation": investigation,
        "callback_thread": callback_thread,
        "evidence": schema_evidence(evidence, case_id)[:32],
        "limitations": limitations[:1024],
    }
    return validate_boundary_record(record)


def write_runner_result(evidence_root: Path, result):
    write_json(evidence_root / "result.json", result)


def run_case(case_id: str, sdk_path: Path, reaper_value: str, evidence_dir: Path):
    started = utc_now()
    evidence_root = safe_evidence_dir(evidence_dir) / case_id
    evidence_root.mkdir(parents=True, exist_ok=True)
    case_evidence = []
    result = {
        "version": 1,
        "case_id": case_id,
        "started_utc": started,
        "command": [sys.executable, str(Path(__file__)), "--sdk", str(sdk_path),
                    "--reaper", str(reaper_value), "--case", case_id,
                    "--evidence-dir", str(evidence_dir)],
        "status": "failed",
        "exit_code": EXIT_FAILED,
        "prerequisites": [],
        "probe_status": "unrun",
        "cleanup": "unrun",
        "inventory_available": False,
        "search_complete": False,
        "investigation": "inconclusive",
        "callback_thread": "unknown",
        "limitations": "",
        "boundary_record": None,
        "error": None,
    }

    def add_evidence(entry):
        if entry not in case_evidence:
            case_evidence.append(entry)

    built = None
    try:
        add_evidence(evidence_file(evidence_root, "invocation.json", result,
                                   "Runner invocation and planned case"))
        reaper = resolve_reaper(reaper_value)
        target = host_target()
        if target is None:
            raise MissingPrerequisite(
                "host", "native target",
                f"No planned native target for {sys.platform}/{platform.machine()}.")
        family = host_family()
        sdk_root = find_sdk_root(sdk_path)
        wdl_root = find_wdl_root(sdk_root)
        identity = validate_pins(sdk_root, wdl_root)
        result["sdk_identity"] = {key: value for key, value in identity.items()
                                  if key not in ("sdk_root", "wdl_root")}
        result["host"] = {
            "target": target,
            "os_family": family,
            "native_arch": "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64",
            "os_version": platform.platform(),
            "reaper": str(reaper),
            "reaper_build": None,
        }
        add_evidence(evidence_file(evidence_root, "sdk-identity.json", result["sdk_identity"],
                                   "Pinned SDK and WDL files and revisions"))

        built = build_fixture(evidence_root, sdk_root, wdl_root, target)
        result["package"] = {key: built[key] for key in ("name", "sha256", "bytes")}
        add_evidence(evidence_file(evidence_root, "package.json", built["package"],
                                   "Native fixture build identity"))

        binary = os.environ.get("MCP_REAPER_BINARY")
        if binary:
            proxy_binary = Path(binary).expanduser().resolve()
        else:
            proxy_binary = ROOT / os.environ.get("CARGO_TARGET_DIR", "target") / "release" / (
                "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
        if not proxy_binary.is_file():
            raise MissingPrerequisite(
                "inventory", "built mcp-reaper server",
                f"Build the server or set MCP_REAPER_BINARY; missing {proxy_binary}.")

        with tempfile.TemporaryDirectory(prefix="mcp-reaper-native-boundary-") as temporary:
            scratch = Path(temporary)
            first_root = scratch / "first"
            first_spool = scratch / "first-spool"
            first_probe = first_root / "probe"
            first_root.mkdir(mode=0o700)
            first_spool.mkdir(mode=0o700)
            first_probe.mkdir(mode=0o700)
            first = run_session(case_id, reaper, built["path"], first_root, first_spool,
                                proxy_binary, first_probe, collect_inventory=True)
            result["inventory_available"] = bool(first["inventory"] and first["inventory"].get("available"))
            result["search_complete"] = bool(first["inventory"] and first["inventory"].get("search_complete"))
            if first["inventory"]:
                result["inventory_revision"] = first["inventory"].get("revision")
                result["lua_inventory_sha256"] = first["inventory"].get("artifact_sha256")
                add_evidence(evidence_file(evidence_root, "lua-inventory-search.json", first["inventory"],
                                           "Actual Lua/provider inventory search"))
            if first["audio"]:
                result["audio"] = first["audio"]
                result["probe_status"] = "observed" if first["audio"].get("passed") else "failed"
            if first["hook"]:
                result["hook"] = first["hook"]
                result["probe_status"] = "observed" if first["hook"].get("physical_input_observed") else "missing_physical_input"
            result["cleanup"] = "confirmed" if cleanup_confirmed(first) else "failed"
            result["session"] = {
                "missing": first["missing"],
                "error": first["error"],
                "cleanup_error": first["cleanup_error"],
                "inventory_error": first["inventory_error"],
                "traceback": first["traceback"],
            }
            if first["missing"]:
                result["probe_status"] = "missing"

            try:
                copy_evidence(evidence_root, first_probe.parent / "evidence" / "load.json", "load.json",
                              "Extension load snapshot")
            except Exception:
                pass
            for name, description in (("audio-before-registration.json", "Audio hook counters before registration"),
                                      ("audio-before.json", "Audio hook counters after registration"),
                                      ("audio-after.json", "Audio hook counters after playback"),
                                      ("audio-disabled-start.json", "Counters after audio-hook deregistration"),
                                      ("audio-disabled-end.json", "Counters after disabled interval"),
                                      ("audio-observation.json", "Audio-thread oracle comparison"),
                                      ("audio-device.json", "Open audio device"),
                                      ("hook-loaded.json", "hookcommand2 load/registration snapshot"),
                                      ("hook-physical-window.json", "Physical-input observation window"),
                                      ("hook-after-unregister.json", "hookcommand2 deregistration"),
                                      ("hook-post-deregister-window.json", "Physical input repeated after deregistration"),
                                      ("hook-reregistered.json", "hookcommand2 re-registration"),
                                      ("hook-final.json", "hookcommand2 final state"),
                                      ("hook-observation.json", "hookcommand2 local observation"),
                                      ("unload.json", "Extension unload snapshot"),
                                      ("cleanup.json", "Host cleanup result"),
                                      ("inventory-artifact.json", "Immutable REAPER Lua/provider inventory artifact"),
                                      ("resource-identity.json", "Disposable resource path identity")):
                source = first_probe.parent / "evidence" / name
                if source.is_file():
                    add_evidence(copy_evidence(evidence_root, source, name, description))

            if (case_id == "WF.SDK.01" and first["audio"] and first["audio"].get("passed")
                    and not first["missing"] and not first["error"] and not first["cleanup_error"]):
                second_root = scratch / "second"
                second_spool = scratch / "second-spool"
                second_probe = second_root / "probe"
                second_root.mkdir(mode=0o700)
                second_spool.mkdir(mode=0o700)
                second_probe.mkdir(mode=0o700)
                second = run_session(case_id, reaper, built["path"], second_root, second_spool,
                                     proxy_binary, second_probe, collect_inventory=False)
                result["reload"] = {
                    "audio": second["audio"],
                    "cleanup": second["cleanup"],
                    "missing": second["missing"],
                    "error": second["error"],
                    "cleanup_error": second["cleanup_error"],
                }
                if not (second["audio"] and second["audio"].get("passed")):
                    raise ProbeFailure(
                        f"The audio-hook probe did not reproduce after unload/reload: "
                        f"{second['error'] or second['missing'] or 'no audio observation'}")
                if not cleanup_confirmed(second):
                    raise ProbeFailure("The reload cleanup was not confirmed.")
                add_evidence(evidence_file(evidence_root, "reload.json", result["reload"],
                                           "Second isolated load of the same fixture and audio-hook oracle"))

        inventory = first["inventory"] if first["inventory"] and first["inventory"].get("available") else None
        if first["missing"]:
            investigation, exit_code = "inconclusive", EXIT_MISSING
            result["prerequisites"].append(first["missing"])
            result["error"] = first["error"]
        elif first["error"] or first["cleanup_error"]:
            investigation, exit_code = "inconclusive", EXIT_FAILED
            result["error"] = first["error"] or first["cleanup_error"]
        else:
            investigation, exit_code = decide_investigation(case_id, first, inventory)
        result["investigation"] = investigation
        result["exit_code"] = exit_code
        callback_thread = "unknown"
        if first.get("audio"):
            callback_thread = first["audio"]["after"].get("callback_thread", "unknown")
        elif first.get("hook") and first["hook"].get("physical_input_observed"):
            callback_thread = first["hook"]["after"].get("hook_thread_name", "unknown")
        result["callback_thread"] = callback_thread

        limitations = (
            f"Target {target} ({result['host']['native_arch']}); invocation: "
            f"{shlex.join(result['command'])}. "
            "Limited to this disposable host, pinned SDK/WDL ABI and recorded inventory. "
            "A native callback here does not establish physical key/MIDI delivery or any Lua/provider route; "
            "offline accessor samples are a different execution context."
        )
        if case_id == "WF.SDK.02":
            limitations += (" No physical key or MIDI input was observed in an unattended run; "
                            "generated action invocation is not used as evidence.")
        if inventory is None:
            limitations += " The installed Lua/provider inventory was unavailable, so no absent/Lua decision is claimed."
        elif not inventory.get("search_complete"):
            limitations += " The inventory search did not include a positive-control symbol, so absence is not claimed."
        if first.get("audio") and not first["audio"].get("passed"):
            limitations += " The audio oracle did not match, so the native callback is not qualified."
        if first.get("missing"):
            limitations += f" Missing prerequisite: {first['missing']['name']} ({first['missing']['detail']})."
        result["limitations"] = limitations

        if inventory is not None:
            profile_id = boundary_profile_id(target, inventory)
            result["profile_id"] = profile_id
            record = make_boundary_record(
                case_id, profile_id, identity["sdk_revision"], inventory, first,
                investigation, callback_thread, case_evidence, limitations)
            result["boundary_record"] = record
            add_evidence(evidence_file(evidence_root, "native-boundary.json", record,
                                       "WF-02 native boundary decision record"))
        else:
            result["profile_id"] = boundary_profile_id(target, None)

        if result["cleanup"] != "confirmed":
            exit_code = EXIT_FAILED
        result["status"] = {
            EXIT_PASS: "passed",
            EXIT_FAILED: "failed",
            EXIT_MISSING: "inconclusive",
        }[exit_code]
        result["exit_code"] = exit_code
        result["completed_utc"] = utc_now()
        add_evidence(evidence_file(evidence_root, "result.json", result,
                                   "Complete WF-02 runner result and exit mapping"))
        return result, evidence_root
    except MissingPrerequisite as error:
        result["status"] = "inconclusive"
        result["exit_code"] = EXIT_MISSING
        result["probe_status"] = "missing"
        result["prerequisites"].append(error.record())
        result["error"] = str(error)
        result["limitations"] = (result["limitations"] or "Missing prerequisite.")[:1024]
        result["completed_utc"] = utc_now()
        add_evidence(evidence_file(evidence_root, "result.json", result,
                                   "WF-02 missing prerequisite and exit mapping"))
        return result, evidence_root
    except ProbeFailure as error:
        result["status"] = "failed"
        result["exit_code"] = EXIT_FAILED
        result["probe_status"] = "failed"
        result["error"] = str(error)
        result["completed_utc"] = utc_now()
        add_evidence(evidence_file(evidence_root, "result.json", result,
                                   "WF-02 failed probe and exit mapping"))
        return result, evidence_root
    except Exception as error:
        result["status"] = "failed"
        result["exit_code"] = EXIT_FAILED
        result["probe_status"] = "failed"
        result["error"] = f"{type(error).__name__}: {error}"
        result["traceback"] = traceback.format_exc()
        result["completed_utc"] = utc_now()
        add_evidence(evidence_file(evidence_root, "result.json", result,
                                   "WF-02 unexpected failure and exit mapping"))
        return result, evidence_root
    finally:
        if built is not None:
            built["holder"].cleanup()


# ---------------------------------------------------------------------------
# Offline deterministic tests


def _extract_function(source: str, signature: str):
    start = source.find(signature)
    if start < 0:
        raise AssertionError(f"missing function {signature}")
    brace = source.find("{", start)
    if brace < 0:
        raise AssertionError(f"missing body for {signature}")
    depth = 0
    for index in range(brace, len(source)):
        character = source[index]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return source[brace:index + 1]
    raise AssertionError(f"unterminated function {signature}")


def self_test() -> int:
    tests = []

    def check(name, function):
        function()
        tests.append(name)

    def evidence_safety():
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-boundary-self-") as temporary:
            accepted = safe_evidence_dir(Path(temporary) / "evidence")
            assert accepted.is_dir()
            for rejected in (Path("/"), Path.home()):
                try:
                    safe_evidence_dir(rejected)
                except MissingPrerequisite:
                    pass
                else:
                    raise AssertionError(f"unsafe evidence path accepted: {rejected}")
            primary = primary_resource_path()
            try:
                safe_evidence_dir(primary / "boundary-evidence")
            except MissingPrerequisite:
                pass
            else:
                raise AssertionError("primary REAPER resource path accepted")

    def target_mapping():
        assert target_for("darwin", "arm64", "posix") == "aarch64-apple-darwin"
        assert target_for("darwin", "x86_64", "posix") is None
        assert target_for("linux", "x86_64", "posix") == "x86_64-unknown-linux-gnu"
        assert target_for("linux", "aarch64", "posix") == "aarch64-unknown-linux-gnu"
        assert target_for("win32", "AMD64", "nt") == "x86_64-pc-windows-msvc"
        assert target_for("win32", "ARM64", "nt") == "aarch64-pc-windows-msvc"

    def pins():
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-boundary-pins-") as temporary:
            root = Path(temporary)
            sdk = root / "sdk"
            wdl = root / "WDL"
            (sdk / "sdk").mkdir(parents=True)
            (wdl / "WDL/swell").mkdir(parents=True)
            (sdk / "sdk/reaper_plugin.h").write_text("plugin", encoding="utf-8")
            (sdk / "sdk/reaper_plugin_functions.h").write_text("functions", encoding="utf-8")
            (wdl / "WDL/swell/swell.h").write_text("swell", encoding="utf-8")
            pins_value = {
                "sdk": {"commit": "a" * 40, "files": {
                    "sdk/reaper_plugin.h": sha256_text("plugin"),
                    "sdk/reaper_plugin_functions.h": sha256_text("functions"),
                }},
                "wdl": {"commit": "b" * 40, "files": {
                    "WDL/swell/swell.h": sha256_text("swell"),
                }},
            }
            identity = validate_pins(sdk / "sdk", wdl, pins_value)
            assert identity["sdk_commit"] == "a" * 40
            assert identity["wdl_commit"] == "b" * 40
            (sdk / "sdk/reaper_plugin.h").write_text("changed", encoding="utf-8")
            try:
                validate_pins(sdk / "sdk", wdl, pins_value)
            except MissingPrerequisite:
                pass
            else:
                raise AssertionError("changed SDK bytes accepted")

    def decision_mapping():
        good_inventory = {"available": True, "search_complete": True, "lua_candidates": []}
        assert decide_investigation("WF.SDK.01", {"audio": {"passed": True}}, good_inventory) == (
            "sdk_only", EXIT_PASS)
        assert decide_investigation("WF.SDK.01", {"audio": {"passed": False}}, good_inventory) == (
            "inconclusive", EXIT_FAILED)
        assert decide_investigation("WF.SDK.01", {"audio": {"passed": True}},
                                    {"available": False}) == ("inconclusive", EXIT_MISSING)
        assert decide_investigation("WF.SDK.02", {"hook": {"physical_input_observed": False}},
                                    good_inventory) == ("inconclusive", EXIT_MISSING)
        assert decide_investigation("WF.SDK.02", {"hook": {
            "physical_input_observed": True, "registration_ok": True,
            "deregistration_ok": True,
            "post_deregister_stopped": True}}, good_inventory) == ("sdk_only", EXIT_PASS)
        assert decide_investigation("WF.SDK.02", {"hook": {
            "physical_input_observed": True, "registration_ok": True,
            "deregistration_ok": True,
            "post_deregister_stopped": False}}, good_inventory) == (
            "inconclusive", EXIT_FAILED)
        assert decide_investigation("WF.SDK.02", {"hook": {
            "physical_input_observed": True, "registration_ok": True,
            "deregistration_ok": True,
            "post_deregister_stopped": True}}, {**good_inventory,
                                                "lua_candidates": [{"term": "hookcommand2"}]}) == (
            "inconclusive", EXIT_MISSING)

    def record_contract():
        evidence = [{"path": "WF.SDK.01/build.log", "sha256": "0" * 64,
                     "description": "build"}]
        record = {
            "version": 1, "case_id": "WF.SDK.01", "profile_id": "private-test",
            "capability": "audio_thread_dsp", "hook_name": "audio_hook",
            "sdk_revision": "reaper-sdk@test", "lua_inventory_sha256": "1" * 64,
            "investigation": "sdk_only", "callback_thread": "audio",
            "evidence": evidence, "limitations": "Self-test only.",
        }
        validate_boundary_record(record)
        broken = {**record, "evidence": []}
        try:
            validate_boundary_record(broken)
        except AssertionError:
            pass
        else:
            raise AssertionError("sdk_only without evidence accepted")
        broken = {**record, "lua_inventory_sha256": "short"}
        try:
            validate_boundary_record(broken)
        except AssertionError:
            pass
        else:
            raise AssertionError("short inventory digest accepted")

    def source_audit():
        source = FIXTURE_SOURCE.read_text(encoding="utf-8")
        callback = _extract_function(source, "void on_audio(")
        forbidden = ["fopen", "fwrite", "printf", "snprintf", "malloc", "calloc", "new ",
                     "std::string", "std::vector", "reaper.", "lua", "mutex", "ofstream",
                     "write_text_file", "plugin_register"]
        for token in forbidden:
            assert token not in callback, f"real-time callback contains forbidden token {token!r}"
        for token in ("std::atomic", "std::memory_order_relaxed", "fetch_add", "compare_exchange"):
            assert token in source, f"missing atomic primitive {token}"
        for token in ("std::memory_order_relaxed", "fetch_add", ".load(", ".store("):
            assert token in callback, f"real-time callback lacks {token}"
        for token in ("audio_register_calls", "audio_deregister_calls",
                      "hook_register_calls", "hook_unregister_calls",
                      "audio_thread", "pre_thread", "post_thread"):
            assert token in source, f"missing explicit counter/thread field {token}"
        hook = _extract_function(source, "int hook_command2(")
        assert "return 0;" in hook, "hookcommand2 must return false so dispatch continues"
        assert "Main_OnCommand" not in source, "fixture must not replace the physical input route"
        assert "custom_action" in source and "hookcommand2" in source

    def build_command_safety():
        sdk = Path("/tmp/sdk")
        wdl = Path("/tmp/WDL")
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-boundary-cmd-") as temporary:
            build_dir = Path(temporary)
            command, binary = build_command("/usr/bin/clang++", "clang", "macos",
                                            "aarch64-apple-darwin", sdk, wdl, build_dir)
            assert command[-1] == str(binary)
            assert "-dynamiclib" in command and str(FIXTURE_SOURCE) in command
            assert "-O2" in command and "-std=c++17" in command
            assert str(build_dir) in str(binary)
            assert binary.name.startswith("reaper_") and binary.suffix == ".dylib"

    def evidence_path_contract():
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-boundary-evidence-") as temporary:
            root = Path(temporary)
            item = evidence_file(root, "WF.SDK.01/value.json", {"ok": True}, "value")
            assert item["path"] == "WF.SDK.01/value.json"
            assert len(item["sha256"]) == 64
            try:
                evidence_file(root, "../escape", "bad", "bad")
            except ProbeFailure:
                pass
            else:
                raise AssertionError("escaping evidence path accepted")
            try:
                evidence_file(root, "/absolute", "bad", "bad")
            except ProbeFailure:
                pass
            else:
                raise AssertionError("absolute evidence path accepted")

    def fixture_files():
        assert FIXTURE_PROJECT.is_file()
        assert "REAPER_PROJECT" in FIXTURE_PROJECT.read_text(encoding="utf-8")
        pins_value = json.loads(PINS_PATH.read_text(encoding="utf-8"))
        assert len(pins_value["sdk"]["commit"]) == 40
        assert len(pins_value["wdl"]["commit"]) == 40
        assert all(len(value) == 64 for value in pins_value["sdk"]["files"].values())
        assert all(len(value) == 64 for value in pins_value["wdl"]["files"].values())

    def cleanup_semantics():
        assert cleanup_confirmed({"cleanup": {"cleanup": "confirmed"}})
        assert cleanup_confirmed({"cleanup": {"cleanup": "confirmed", "exit_code": 0}})
        assert cleanup_confirmed({"cleanup": "confirmed"})
        assert not cleanup_confirmed({"cleanup": {"cleanup": "failed"}})
        assert not cleanup_confirmed({"cleanup": None})
        assert not cleanup_confirmed({})

    check("evidence path isolation", evidence_safety)
    check("native target mapping", target_mapping)
    check("SDK and WDL pin validation", pins)
    check("outcome and exit mapping", decision_mapping)
    check("cleanup disposition semantics", cleanup_semantics)
    check("native-boundary record contract", record_contract)
    check("real-time callback source audit", source_audit)
    check("build command construction", build_command_safety)
    check("evidence path contract", evidence_path_contract)
    check("fixture project and pin files", fixture_files)

    print(json.dumps({"self_test": "passed", "tests": len(tests), "names": tests},
                     ensure_ascii=False, sort_keys=True))
    return EXIT_PASS


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true",
                        help="Run offline deterministic safety and evidence tests.")
    parser.add_argument("--sdk", type=Path, help="Pinned REAPER Extensions SDK checkout.")
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"),
                        help="REAPER executable (or REAPER_EXE).")
    parser.add_argument("--case", choices=sorted(CASES), help="WF-02 case to run.")
    parser.add_argument("--evidence-dir", type=Path, help="Evidence bundle directory.")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    missing = [name for name in ("sdk", "case", "evidence_dir")
               if getattr(args, name) is None]
    if missing:
        parser.error("the following arguments are required: " + ", ".join(
            "--" + name.replace("_", "-") for name in missing))

    try:
        result, evidence_root = run_case(args.case, args.sdk, args.reaper, args.evidence_dir)
    except MissingPrerequisite as error:
        print(json.dumps({
            "case_id": args.case,
            "status": "inconclusive",
            "exit_code": EXIT_MISSING,
            "investigation": "inconclusive",
            "evidence_dir": str(args.evidence_dir),
            "error": str(error),
        }, ensure_ascii=False, sort_keys=True))
        return EXIT_MISSING
    except OSError as error:
        print(json.dumps({
            "case_id": args.case,
            "status": "inconclusive",
            "exit_code": EXIT_MISSING,
            "investigation": "inconclusive",
            "evidence_dir": str(args.evidence_dir),
            "error": f"{type(error).__name__}: {error}",
        }, ensure_ascii=False, sort_keys=True))
        return EXIT_MISSING
    print(json.dumps({
        "case_id": result["case_id"],
        "status": result["status"],
        "exit_code": result["exit_code"],
        "investigation": result["investigation"],
        "evidence_dir": str(evidence_root),
        "error": result.get("error"),
    }, ensure_ascii=False, sort_keys=True))
    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
