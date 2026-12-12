#!/usr/bin/env python3
"""Deterministic offline acceptance runner for the active implementation swarm.

The runner never starts REAPER, a UI, a network client or any signing
credentialed workflow.  Every check is an explicit command with declared
prerequisites.  Missing prerequisites produce ``blocked`` records; a command
that runs and violates its contract produces ``failed``.

Exit codes:
    0  every selected offline check passed
    1  at least one check failed
    2  no check failed, but at least one check was blocked

Use ``--self-test`` to exercise the runner itself against controlled fake
commands without running the real acceptance registry.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"
EXIT_PASS = 0
EXIT_FAILED = 1
EXIT_BLOCKED = 2
DEFAULT_DIAGNOSTIC_LINES = 40
DEFAULT_DIAGNOSTIC_BYTES = 8192
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PRIORITY_PATTERN = re.compile(
    r"(?i)(?:\bFAILED\b|\bpanicked\b|\bassert(?:ion)?\b|\bTraceback\b|\bError\b)"
)

# These environment variables would let a test escape the offline boundary or
# touch an operator's signing/notary credentials.  The runner removes them
# before invoking every child process.
STRIPPED_NAMES = {
    "REAPER_EXE",
    "REAPER_RESOURCE_DIR",
    "MCP_REAPER_COMPARISON_EXE",
    "MCP_REAPER_TEST_USER_PLUGINS",
    "MCP_REAPER_EVIDENCE_DIR",
    "MCP_REAPER_ARTIFACT_DIR",
    "MCP_REAPER_COVERAGE_FILE",
    "MCP_REAPER_PROFILE_ID",
    "MCP_REAPER_BRIDGE_DIR",
    "MCP_REAPER_PROBE_DIR",
    "MCP_REAPER_SIGNING_KEY_PASSPHRASE",
    "MCP_REAPER_GATEKEEPER_ARTIFACT",
    "GH_TOKEN",
    "GITHUB_TOKEN",
}
STRIPPED_PREFIXES = (
    "MCP_REAPER_ARCHIVE_SIGNING_",
    "MCP_REAPER_SIGNING_",
    "MCP_REAPER_SIGN_",
    "MCP_REAPER_MACOS_",
    "MCP_REAPER_NOTARY_",
    "MCP_REAPER_GATEKEEPER_",
)


PYTHON_COMPILE_SCRIPT = r"""
import sys
from pathlib import Path

root = Path(sys.argv[1])
paths = []
for base in (root / "scripts", root / "tests"):
    if not base.is_dir():
        continue
    for path in base.rglob("*.py"):
        if any(part in {"__pycache__", "node_modules", ".git", "target"} for part in path.parts):
            continue
        paths.append(path)

failures = []
for path in sorted(set(paths)):
    try:
        compile(path.read_bytes(), str(path), "exec")
    except (SyntaxError, ValueError, UnicodeError) as error:
        try:
            name = path.relative_to(root)
        except ValueError:
            name = path
        if isinstance(error, SyntaxError):
            detail = f"{name}:{error.lineno}:{error.offset}: {error.msg}"
        else:
            detail = f"{name}: {error}"
        failures.append(detail)

if failures:
    print("\n".join(failures))
    raise SystemExit(1)
print(f"compiled {len(set(paths))} Python files in memory")
"""


LUA_LOADFILE_SCRIPT = r"""
local path = os.getenv("MCP_REAPER_LUA_FILE")
if not path or path == "" then
    io.stderr:write("MCP_REAPER_LUA_FILE is not set\n")
    os.exit(2)
end
local chunk, problem = loadfile(path)
if not chunk then
    io.stderr:write(path .. ": " .. tostring(problem) .. "\n")
    os.exit(1)
end
"""


@dataclasses.dataclass(frozen=True)
class Check:
    id: str
    category: str
    description: str
    command: Tuple[str, ...]
    timeout: float = 300.0
    # Empty by default. An unclassified exit 2 can be argparse usage or a
    # genuine assertion failure, so only check interfaces that document 2 as
    # a prerequisite/blocked outcome opt in explicitly.
    blocked_exit_codes: Tuple[int, ...] = ()
    requires: Tuple[str, ...] = ()
    env: Dict[str, str] = dataclasses.field(default_factory=dict)
    cwd: Path = ROOT

    def as_json(self, missing: Sequence[str] = ()) -> Dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "description": self.description,
            "command": list(self.command),
            "cwd": display_path(self.cwd),
            "timeout_seconds": self.timeout,
            "blocked_exit_codes": list(self.blocked_exit_codes),
            "requires": list(self.requires),
            "missing_prerequisites": list(missing),
            "available": not missing,
        }


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except (OSError, ValueError):
        return str(path)


def find_lua() -> Tuple[Optional[str], Optional[str]]:
    candidates: List[str] = []
    for name in ("MCP_REAPER_LUA", "LUA"):
        value = os.environ.get(name)
        if value:
            candidates.append(value)
    candidates.extend(("lua", "lua5.5", "lua5.4", "lua5.3", "luajit"))

    seen = set()
    for candidate in candidates:
        executable = shutil.which(candidate)
        if not executable or executable in seen:
            continue
        seen.add(executable)
        try:
            result = subprocess.run(
                [executable, "-e", "io.write(_VERSION)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"Lua\s+(\d+)\.(\d+)", result.stdout or "")
        if result.returncode != 0 or not match:
            continue
        version = (int(match.group(1)), int(match.group(2)))
        if version >= (5, 3):
            return executable, f"{version[0]}.{version[1]}"
    return None, None


def clean_environment(scratch: Path) -> Dict[str, str]:
    original_temp = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    environment = os.environ.copy()
    for name in list(environment):
        if name in STRIPPED_NAMES or any(name.startswith(prefix) for prefix in STRIPPED_PREFIXES):
            environment.pop(name, None)
    if not environment.get("MCP_CLIENTS_PYTHON"):
        candidates = []
        configured = environment.get("MCP_REAPER_PYTHON_CLIENT")
        if configured:
            candidates.append(Path(configured).expanduser())
        candidates.extend([
            ROOT / ".venv-mcp-clients" / "bin" / "python",
            original_temp / "opencode" / "mcp-clients-venv" / "bin" / "python",
        ])
        for candidate in candidates:
            if candidate.is_file():
                environment["MCP_CLIENTS_PYTHON"] = str(candidate)
                break
    environment.update({
        "CARGO_NET_OFFLINE": "true",
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "NPM_CONFIG_OFFLINE": "true",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "TZ": "UTC",
        "TEMP": str(scratch),
        "TMP": str(scratch),
        "TMPDIR": str(scratch),
    })
    return environment


def missing_prerequisites(
    check: Check,
    *,
    lua_path: Optional[str],
    release_binary: Path,
    lua_version: Optional[str] = None,
) -> List[str]:
    missing: List[str] = []
    for requirement in check.requires:
        if requirement == "lua":
            if lua_path is None:
                missing.append("Lua >= 5.3 is not available")
            continue
        if requirement == "lua54":
            if lua_path is None:
                missing.append("Lua >= 5.4 is not available")
            else:
                try:
                    major, minor = (int(part) for part in (lua_version or "0.0").split(".", 1))
                except ValueError:
                    major, minor = 0, 0
                if (major, minor) < (5, 4):
                    missing.append(f"Lua >= 5.4 is required (found {lua_version or 'unknown'})")
            continue
        if requirement == "release-binary":
            if not release_binary.is_file():
                missing.append(f"missing build artifact {display_path(release_binary)}")
            continue
        if requirement.startswith("file:"):
            path = ROOT / requirement[len("file:"):]
            if not path.is_file():
                missing.append(f"missing file {display_path(path)}")
            continue
        if requirement.startswith("dir:"):
            path = ROOT / requirement[len("dir:"):]
            if not path.is_dir():
                missing.append(f"missing directory {display_path(path)}")
            continue
        if requirement.startswith("command:"):
            name = requirement[len("command:"):]
            if shutil.which(name) is None:
                missing.append(f"missing command {name}")
            continue
        if requirement.startswith("command-any:"):
            names = [name for name in requirement[len("command-any:"):].split(",") if name]
            if not any(shutil.which(name) for name in names):
                missing.append("missing any command: " + ", ".join(names))
            continue
        if requirement.startswith("interface:"):
            # Predeclared planned suites stay blocked until their actual CLI
            # help is reviewed and a non-native invocation is recorded here.
            missing.append(
                "non-native interface not yet confirmed: "
                + requirement[len("interface:"):]
            )
            continue
        if requirement.startswith("python-module:"):
            name = requirement[len("python-module:"):]
            configured = os.environ.get("MCP_REAPER_PYTHON_CLIENT")
            if configured:
                executable = shutil.which(configured)
                if executable is None and Path(configured).expanduser().is_file():
                    executable = str(Path(configured).expanduser())
                if executable is None:
                    missing.append(f"configured Python client is unavailable: {configured}")
                else:
                    try:
                        result = subprocess.run(
                            [executable, "-c", f"import {name}"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=20,
                            check=False,
                        )
                    except (OSError, subprocess.SubprocessError):
                        missing.append(f"configured Python client could not be checked: {configured}")
                    else:
                        if result.returncode != 0:
                            missing.append(
                                f"configured Python client {configured} lacks module {name}"
                            )
            else:
                try:
                    found = importlib.util.find_spec(name) is not None
                except (ImportError, AttributeError, ValueError):
                    found = False
                if not found:
                    missing.append(f"missing Python module {name}")
            continue
        missing.append(f"unknown prerequisite {requirement}")
    return missing


def bounded_output(
    stdout: str,
    stderr: str,
    maximum_lines: int,
    maximum_bytes: int,
) -> Tuple[List[str], bool]:
    chunks = []
    if stdout.strip():
        chunks.append("stdout:\n" + stdout.rstrip())
    if stderr.strip():
        chunks.append("stderr:\n" + stderr.rstrip())
    text = ANSI_ESCAPE.sub("", "\n".join(chunks)).strip()
    if not text:
        return [], False

    truncated = False
    if len(text) > maximum_bytes:
        text = "... diagnostics truncated ...\n" + text[-maximum_bytes:]
        truncated = True
    lines = text.splitlines()
    if len(lines) > maximum_lines:
        marker = "... diagnostics truncated ..."
        if maximum_lines <= 1:
            lines = [marker]
        else:
            lines = [marker] + lines[-(maximum_lines - 1):]
        truncated = True
    return lines, truncated


def priority_lines(stdout: str, stderr: str, maximum: int) -> List[str]:
    selected: List[str] = []
    for label, text in (("stdout", stdout), ("stderr", stderr)):
        for line in ANSI_ESCAPE.sub("", text).splitlines():
            if not PRIORITY_PATTERN.search(line):
                continue
            value = f"{label}: {line.strip()[:500]}"
            if value not in selected:
                selected.append(value)
            if len(selected) >= maximum:
                return selected
    return selected


def failure_diagnostics(
    stdout: str,
    stderr: str,
    maximum_lines: int,
    maximum_bytes: int,
) -> Tuple[List[str], bool]:
    """Keep panic/assertion lines visible before a bounded output tail."""

    priorities = priority_lines(stdout, stderr, max(1, maximum_lines // 2))
    tail_budget = max(
        1, maximum_lines - len(priorities) - (1 if priorities else 0)
    )
    tail, truncated = bounded_output(stdout, stderr, tail_budget, maximum_bytes)
    lines = priorities
    if tail:
        if priorities:
            lines = priorities + ["... tail ..."] + tail
        else:
            lines = tail

    text = "\n".join(lines)
    if len(text) > maximum_bytes:
        truncated = True
        prefix = "\n".join(priorities)
        separator = "\n...\n" if priorities and tail else ""
        budget = maximum_bytes - len(prefix) - len(separator)
        if budget <= 0:
            lines = [prefix[:maximum_bytes]]
        else:
            tail_text = "\n".join(tail)
            lines = priorities
            if tail:
                lines += ["..."] + tail_text[-budget:].splitlines()
    if len(lines) > maximum_lines:
        lines = lines[:maximum_lines]
        truncated = True
    return lines, truncated


def public_record(record: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in record.items() if not key.startswith("_")}


def attach_failure_logs(
    records: Sequence[Dict[str, Any]],
    summary_path: Optional[str],
) -> None:
    """Write full failed-check stdout/stderr beside an existing --summary."""

    if not summary_path:
        return
    summary = Path(summary_path).expanduser()
    parent = summary.parent
    if not parent.is_dir():
        return
    log_directory = parent / (summary.stem + ".logs")
    try:
        log_directory.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        return

    for index, record in enumerate(records, 1):
        if record["status"] != STATUS_FAILED:
            continue
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", record["id"]).strip("._-") or "check"
        raw_logs: Dict[str, Any] = {"directory": log_directory.name}
        for stream in ("stdout", "stderr"):
            data = str(record.get(f"_{stream}", "")).encode("utf-8", "replace")
            path = log_directory / f"{index:02d}-{safe_id}.{stream}.log"
            try:
                path.write_bytes(data)
            except OSError as error:
                record["raw_logs_error"] = f"could not write {stream} log: {error}"
                continue
            raw_logs[stream] = {
                "path": f"{log_directory.name}/{path.name}",
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        if len(raw_logs) > 1:
            record["raw_logs"] = raw_logs


def run_check(
    check: Check,
    *,
    lua_path: Optional[str],
    release_binary: Path,
    base_environment: Dict[str, str],
    diagnostic_lines: int,
    diagnostic_bytes: int,
    lua_version: Optional[str] = None,
) -> Dict[str, Any]:
    missing = missing_prerequisites(
        check, lua_path=lua_path, release_binary=release_binary, lua_version=lua_version
    )
    record: Dict[str, Any] = {
        "id": check.id,
        "category": check.category,
        "description": check.description,
        "command": list(check.command),
        "cwd": display_path(check.cwd),
        "env": dict(sorted(check.env.items())),
        "timeout_seconds": check.timeout,
        "blocked_exit_codes": list(check.blocked_exit_codes),
        "requires": list(check.requires),
        "status": STATUS_BLOCKED,
        "exit_code": None,
        "duration_seconds": 0.0,
        "diagnostics": [],
        "diagnostics_truncated": False,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "_stdout": "",
        "_stderr": "",
    }
    if missing:
        record["diagnostics"] = ["missing prerequisite: " + item for item in missing]
        return record

    environment = base_environment.copy()
    environment.update(check.env)
    started = time.monotonic()
    try:
        result = subprocess.run(
            list(check.command),
            cwd=check.cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=check.timeout,
            check=False,
        )
    except FileNotFoundError:
        record["status"] = STATUS_BLOCKED
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        record["diagnostics"] = [f"missing command {check.command[0]}"]
        return record
    except subprocess.TimeoutExpired as error:
        record["status"] = STATUS_FAILED
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        stdout = error.stdout if isinstance(error.stdout, str) else ""
        stderr = error.stderr if isinstance(error.stderr, str) else ""
        record["_stdout"] = stdout
        record["_stderr"] = stderr
        lines, truncated = failure_diagnostics(
            stdout, stderr, max(1, diagnostic_lines - 1), diagnostic_bytes
        )
        record["diagnostics"] = [f"timed out after {check.timeout:.0f} seconds"] + lines
        record["diagnostics_truncated"] = truncated
        return record
    except OSError as error:
        record["status"] = STATUS_FAILED
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        record["diagnostics"] = [f"could not start command: {error}"]
        return record

    record["duration_seconds"] = round(time.monotonic() - started, 3)
    record["exit_code"] = result.returncode
    record["stdout_bytes"] = len(result.stdout.encode("utf-8", "replace"))
    record["stderr_bytes"] = len(result.stderr.encode("utf-8", "replace"))
    if result.returncode != 0:
        record["_stdout"] = result.stdout
        record["_stderr"] = result.stderr
    if result.returncode == 0:
        record["status"] = STATUS_PASSED
        return record
    if result.returncode in check.blocked_exit_codes:
        record["status"] = STATUS_BLOCKED
        lines, truncated = bounded_output(
            result.stdout, result.stderr, max(1, diagnostic_lines - 1), diagnostic_bytes
        )
        record["diagnostics"] = [
            f"command exited {result.returncode}; classified as blocked by its interface"
        ] + lines
        record["diagnostics_truncated"] = truncated
        return record
    record["status"] = STATUS_FAILED
    lines, truncated = failure_diagnostics(
        result.stdout, result.stderr, max(1, diagnostic_lines - 1), diagnostic_bytes
    )
    record["diagnostics"] = [f"command exited {result.returncode}"] + lines
    record["diagnostics_truncated"] = truncated
    return record


def decide_exit(records: Iterable[Dict[str, Any]]) -> int:
    records = list(records)
    if any(record["status"] == STATUS_FAILED for record in records):
        return EXIT_FAILED
    if any(record["status"] == STATUS_BLOCKED for record in records):
        return EXIT_BLOCKED
    return EXIT_PASS


def release_binary_path() -> Path:
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    if not target.is_absolute():
        target = ROOT / target
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    return target / "release" / executable


def build_checks(
    *,
    lua_path: Optional[str],
    scratch: Path,
    include_conditional: bool,
) -> List[Check]:
    python = sys.executable or "python3"
    lua = lua_path or "lua"
    checks: List[Check] = [
        Check(
            id="rust.fmt-check",
            category="rust",
            description="Rust formatting is checked without modification",
            command=("cargo", "fmt", "--all", "--", "--check"),
            timeout=180,
            requires=("command:cargo", "command:rustfmt", "file:Cargo.toml"),
        ),
        Check(
            id="rust.tests",
            category="rust",
            description="Cargo test suite with the locked dependency graph",
            command=("cargo", "test", "--locked", "--workspace"),
            timeout=1200,
            requires=("command:cargo", "file:Cargo.toml", "file:Cargo.lock"),
        ),
        Check(
            id="syntax.python",
            category="syntax",
            description="Compile every Python source in memory without writing bytecode",
            command=(python, "-c", PYTHON_COMPILE_SCRIPT, str(ROOT)),
            timeout=180,
            requires=(),
        ),
    ]

    bridge_files = sorted((ROOT / "bridge").rglob("*.lua"))
    for path in bridge_files:
        relative = path.relative_to(ROOT).as_posix()
        checks.append(Check(
            id=f"lua.loadfile:{relative}",
            category="syntax",
            description=f"Lua loadfile syntax check for {relative}",
            command=(lua, "-e", LUA_LOADFILE_SCRIPT),
            timeout=30,
            blocked_exit_codes=(2,),
            requires=("lua", f"file:{relative}"),
            env={"MCP_REAPER_LUA_FILE": str(path)},
        ))

    checks.extend([
        Check(
            id="lua.runtime-offline",
            category="runtime",
            description="Deterministic offline runtime adapter, resource and action-context checks",
            command=(lua, "scripts/test-runtime-offline.lua", str(ROOT)),
            timeout=180,
            requires=(
                "lua",
                "file:scripts/test-runtime-offline.lua",
                "dir:bridge",
            ),
        ),
        Check(
            id="runtime.journal",
            category="runtime",
            description="Offline runtime journal, wire, callback, cancellation, shutdown and retention checks",
            command=(python, "scripts/test-runtime-journal.py"),
            timeout=420 if os.name == "nt" else 180,
            blocked_exit_codes=(2,),
            requires=(
                "lua54",
                "file:scripts/test-runtime-journal.py",
                "file:tests/fixtures/runtime-journal.lua",
                "dir:bridge",
            ),
        ),
        Check(
            id="runtime.async-dispatch",
            category="runtime",
            description="Offline deferred scheduler, terminal durability and fake-helper takeover framing checks; not native Rust/REAPER",
            command=(python, "scripts/test-runtime-async.py"),
            timeout=700,
            blocked_exit_codes=(2,),
            requires=(
                "lua54",
                "file:scripts/test-runtime-async.py",
                "file:tests/fixtures/runtime-async-dispatch.lua",
                "file:tests/fixtures/runtime-helper-takeover.lua",
                "file:bridge/mcp_reaper_async.lua",
                "file:bridge/mcp_reaper_runtime.lua",
                "file:bridge/mcp_reaper_bridge.lua",
                "file:bridge/mcp_reaper_bridge_fs.lua",
                "file:bridge/mcp_reaper_runtime_store.lua",
                "dir:bridge",
            ),
        ),
        Check(
            id="artifact.lua-producer",
            category="artifact",
            description="Offline private artifact producer and bounded analysis admission checks",
            command=(lua, "tests/artifacts_lua.lua"),
            timeout=180,
            requires=(
                "lua",
                "file:tests/artifacts_lua.lua",
                "dir:bridge",
            ),
        ),
        Check(
            id="analysis.lua-offline",
            category="artifact",
            description="Offline ART-03 worker manifest, protocol, deadline and compatibility checks",
            command=(python, "scripts/test-analysis-offline.py"),
            timeout=180,
            requires=(
                "lua",
                "file:scripts/test-analysis-offline.py",
                "file:tests/analysis_offline.lua",
                "file:bridge/mcp_reaper_json.lua",
                "file:bridge/mcp_reaper_analysis_worker.lua",
                "dir:bridge",
                "command-any:sha256sum,shasum",
            ),
        ),
        Check(
            id="preferences.offline",
            category="preferences",
            description="Preference conformance against the production Lua module with a fake backend",
            command=(python, "scripts/test-preferences.py", "--offline"),
            timeout=180,
            blocked_exit_codes=(2,),
            requires=(
                "lua",
                "file:scripts/test-preferences.py",
                "file:bridge/mcp_reaper_preferences.lua",
                "dir:tests/fixtures/preferences",
            ),
        ),
        Check(
            id="preferences.sws-bit-regression",
            category="preferences",
            description="Independent SWS preference bit regressions against the production constructor",
            command=(
                lua,
                "tests/fixtures/preferences-independent/sws_bit_regression.lua",
                str(ROOT),
            ),
            timeout=180,
            requires=(
                "lua",
                "file:tests/fixtures/preferences-independent/sws_bit_regression.lua",
                "file:bridge/mcp_reaper_json.lua",
                "file:bridge/mcp_reaper_preferences.lua",
            ),
        ),
        Check(
            id="preferences.surface-self-test",
            category="preferences",
            description="Offline preference-surface classifier self-test; never native evidence",
            command=(python, "scripts/test-preference-surface.py", "--self-test"),
            timeout=120,
            requires=("file:scripts/test-preference-surface.py",),
        ),
        Check(
            id="isolation.offline",
            category="isolation",
            description="RT-04 offline fake-child watchdog and record helper checks",
            command=(python, "scripts/test-isolation-offline.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-isolation-offline.py",
                "file:scripts/test-runtime-isolation.py",
                "dir:tests/fixtures/isolation-offline",
            ),
        ),
        Check(
            id="isolation.self-test",
            category="isolation",
            description="RT-04 launcher, watchdog, percentile and record validator self-test",
            command=(python, "scripts/test-runtime-isolation.py", "--self-test"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=("file:scripts/test-runtime-isolation.py",),
        ),
        Check(
            id="native-boundary.self-test",
            category="native-boundary",
            description="WF-02 offline safety and evidence self-test without an SDK or host",
            command=(python, "scripts/test-native-boundary.py", "--self-test"),
            timeout=300,
            requires=(
                "file:scripts/test-native-boundary.py",
                "dir:tests/fixtures/native_probe",
            ),
        ),
        Check(
            id="packaging.offline",
            category="packaging",
            description="DIST-01/DIST-02 offline packaging and installer tests; sidecars require native POSIX Bash",
            command=(python, "scripts/test-packaging.py"),
            timeout=600,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-packaging.py",
                "file:scripts/package.sh",
                "file:scripts/package-bridge.py",
                "file:scripts/install-bridge.py",
            ),
        ),
        Check(
            id="signing.offline",
            category="signing",
            description="DIST-03 ephemeral-key archive signature and macOS blocked-state tests",
            command=(python, "scripts/test-signing.py"),
            timeout=300,
            requires=(
                "command:openssl",
                "file:scripts/test-signing.py",
                "file:scripts/test-release-verification.py",
                "file:scripts/release-verification.py",
                "file:scripts/sign-package.sh",
                "file:scripts/signing.py",
            ),
        ),
        Check(
            id="render.launcher-offline",
            category="render",
            description="Production render launcher settlement with owned dummy children; no REAPER qualification",
            command=(python, "scripts/test-render-launcher.py"),
            timeout=300,
            env={"MCP_REAPER_STATIC_BINARY": str(release_binary_path())},
            requires=(
                *(("release-binary",) if os.name != "nt" else ()),
                "file:tests/fixtures/render-publisher-launch.lua",
                "lua",
                "file:scripts/test-render-launcher.py",
                "file:tests/fixtures/render-launcher.lua",
                "file:bridge/mcp_reaper_render.lua",
                "file:bridge/mcp_reaper_render_publisher.lua",
                "file:bridge/mcp_reaper_render_publisher_windows.lua",
            ),
        ),
        Check(
            id="workflow.composition-offline",
            category="workflow",
            description="Actual render card and paired composition writer/importer regression without a native host",
            command=(python, "scripts/test-workflow-composition-offline.py"),
            timeout=300,
            requires=(
                "file:scripts/test-workflow-composition-offline.py",
                "file:scripts/workflow_render_cases.py",
                "file:scripts/test-workflows.py",
                "file:scripts/test-native-scripts.py",
                "file:scripts/qualification.py",
            ),
        ),
        Check(
            id="qualification.offline",
            category="qualification",
            description="EVD-01/EVD-03 offline profile, denominator, shard and coverage tests",
            command=(python, "scripts/test-qualification.py"),
            timeout=900,
            requires=(
                "file:scripts/test-qualification.py",
                "file:scripts/qualification.py",
                "file:scripts/build-coverage.py",
            ),
        ),
        Check(
            id="coverage.adversarial",
            category="adversarial",
            description="EVD-01/EVD-03 adversarial producer and verifier cases",
            command=(python, "scripts/test-coverage-adversarial.py"),
            timeout=1200,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-coverage-adversarial.py",
                "file:scripts/qualification.py",
                "file:scripts/build-coverage.py",
                "dir:tests/fixtures/coverage-adversarial",
            ),
        ),
        Check(
            id="install.adversarial",
            category="adversarial",
            description="DIST-02 adversarial install, upgrade, recovery and uninstall cases",
            command=(python, "scripts/test-install-adversarial.py"),
            timeout=600,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-install-adversarial.py",
                "file:scripts/install-bridge.py",
                "dir:tests/fixtures/install-adversarial",
            ),
        ),
        Check(
            id="provider.contracts",
            category="provider",
            description="Offline provider/resource/action conformance with an instrumented fake host",
            command=(python, "scripts/test-provider-contracts.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "lua",
                "file:scripts/test-provider-contracts.py",
                "dir:bridge",
                "dir:tests/fixtures/provider-contracts",
            ),
        ),
        Check(
            id="tool-coverage",
            category="coverage",
            description="Tool-call coverage report acceptance",
            command=(python, "scripts/test-tool-coverage.py"),
            timeout=300,
            requires=(
                "release-binary",
                "file:scripts/test-tool-coverage.py",
                "file:schemas/legacy-tools.json",
            ),
        ),
        Check(
            id="mcp-client-records",
            category="protocol",
            description="Independent client record and transcript acceptance",
            command=(python, "scripts/test-mcp-client-records.py"),
            timeout=300,
            requires=("file:scripts/test-mcp-client-records.py",),
        ),
        Check(
            id="process-ownership",
            category="isolation",
            description="Owned process, cleanup and ownership-boundary acceptance",
            command=(python, "scripts/test-process-ownership.py"),
            timeout=300,
            requires=("file:scripts/test-process-ownership.py",),
        ),
        Check(
            id="transport-deadline",
            category="transport",
            description="Offline transport send/read deadline and owned-child watchdog regression using the actual Mcp client",
            command=(python, "scripts/test-transport-deadline.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-transport-deadline.py",
                "file:scripts/test-reaper.py",
                "file:scripts/test-runtime-isolation.py",
            ),
        ),
        Check(
            id="native-outcome",
            category="native-outcome",
            description="Offline native outcome classifier, publication, report and matrix regression with only the launch boundary faked",
            command=(python, "scripts/test-native-outcome.py", "--self-test"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-native-outcome.py",
                "file:scripts/test-runtime-isolation.py",
                "file:scripts/test-reaper.py",
                "file:scripts/test-runtime.py",
            ),
        ),
        Check(
            id="job-retention",
            category="retention",
            description="Offline job retention, forget, prune and private artifact-writer scenarios against the shipped Lua runtime",
            command=(python, "scripts/test-job-retention.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "lua",
                "file:scripts/test-job-retention.py",
                "file:tests/fixtures/job-retention/driver.lua",
                "file:bridge/mcp_reaper_runtime.lua",
                "file:bridge/mcp_reaper_runtime_store.lua",
                "file:bridge/mcp_reaper_json.lua",
                "file:bridge/mcp_reaper_artifacts.lua",
                "dir:bridge",
            ),
        ),
        Check(
            id="build-provenance",
            category="provenance",
            description="Offline static build provenance, trusted build-info extraction and installer/package identity regression",
            command=(python, "scripts/test-build-provenance.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            env={"MCP_REAPER_BUILD_PROVENANCE_BINARY": str(release_binary_path())},
            requires=(
                "release-binary",
                "file:scripts/test-build-provenance.py",
                "file:crates/server/build.rs",
                "file:crates/server/src/build_identity.rs",
                "file:scripts/install-bridge.py",
                "file:scripts/package-bridge.py",
                "file:scripts/source_provenance.py",
                "command:git",
            ),
        ),
        Check(
            id="mcp-cancellation-observation",
            category="protocol",
            description="Offline MCP cancellation observation regression using actual Python/TypeScript SDK observers",
            command=(python, "scripts/test-mcp-cancellation-observation.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-mcp-cancellation-observation.py",
                "file:tests/fixtures/mcp-cancellation-observation/cases.json",
                "file:tests/fixtures/mcp-cancellation-observation/ts_observer_probe.mjs",
                "file:tests/fixtures/mcp-cancellation-observation/barrier_cases.json",
                "file:tests/fixtures/mcp-cancellation-observation/ts_barrier_probe.mjs",
                "file:tests/fixtures/mcp-cancellation-observation/fake_mcp_stdio.py",
                "file:tests/fixtures/mcp-clients/python/observer.py",
                "file:tests/fixtures/mcp-clients/python/runner.py",
                "file:tests/fixtures/mcp-clients/typescript/observer.mjs",
                "file:tests/fixtures/mcp-clients/typescript/runner.mjs",
                "dir:tests/fixtures/mcp-clients/typescript",
                "command:node",
            ),
        ),
        Check(
            id="startup-evidence",
            category="startup",
            description="Offline startup-failure diagnostics and publication using the real launcher with a fake child",
            command=(python, "scripts/test-startup-evidence.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-startup-evidence.py",
                "file:scripts/test-runtime.py",
                "file:scripts/test-runtime-isolation.py",
                "file:scripts/test-reaper.py",
                "file:tests/fixtures/startup-evidence/fake_reaper.py",
                "dir:tests/fixtures/startup-evidence",
            ),
        ),
        Check(
            id="native-provisioning",
            category="provisioning",
            description="Offline native worker provisioning, installer and real-Lua status regression; no REAPER process",
            command=(python, "scripts/test-native-provisioning.py"),
            timeout=300,
            blocked_exit_codes=(2,),
            env={"MCP_REAPER_STATIC_BINARY": str(release_binary_path())},
            requires=(
                "file:scripts/test-native-provisioning.py",
                "release-binary",
                "lua",
                "file:scripts/test-runtime.py",
                "file:scripts/test-reaper.py",
                "file:scripts/install-bridge.py",
                "file:scripts/source_provenance.py",
                "file:tests/fixtures/native-provisioning/worker_status.lua",
                "dir:bridge",
                "file:bridge/mcp_reaper_analysis_worker.lua",
                "file:bridge/mcp_reaper_runtime_store.lua",
                "file:bridge/mcp_reaper_bridge.lua",
            ),
        ),
        Check(
            id="reapack-publication",
            category="publication",
            description="Offline ReaPack publication archive and CI workflow acceptance; no network or publication",
            command=(python, "scripts/test-reapack-publication.py"),
            timeout=300,
            requires=(
                "file:scripts/test-reapack-publication.py",
                "file:scripts/package-bridge.py",
                "file:.github/workflows/packages.yml",
                "dir:tests/fixtures/reapack-publication",
                "file:tests/fixtures/reapack-publication/index.xml",
                "file:tests/fixtures/reapack-publication/git-config",
                "file:tests/fixtures/reapack-publication/unknown-sentinel.bin",
                "file:tests/fixtures/reapack-publication/bridge/mcp_reaper_bridge.lua",
                "file:tests/fixtures/reapack-publication/bridge/mcp_reaper_module_a.lua",
                "file:tests/fixtures/reapack-publication/bridge/mcp_reaper_module_b.lua",
            ),
        ),
        Check(
            id="preference-baseline",
            category="preferences",
            description="Host-free preference baseline-gate regression using the production harness",
            command=(python, "scripts/test-preference-baseline.py"),
            timeout=300,
            requires=(
                "file:scripts/test-preference-baseline.py",
                "file:scripts/test-preferences.py",
                "dir:tests/fixtures/preferences-baseline/evidence",
                "file:tests/fixtures/preferences-baseline/evidence/effect.json",
                "file:tests/fixtures/preferences-baseline/evidence/label_codec.json",
                "file:tests/fixtures/preferences-baseline/evidence/project_collision.json",
                "file:tests/fixtures/preferences-baseline/evidence/read.json",
                "file:tests/fixtures/preferences-baseline/evidence/scope.json",
            ),
        ),
    ])

    if include_conditional:
        checks.append(Check(
            id="mcp-clients.synthetic",
            category="conditional-protocol",
            description="MCP-01 synthetic protocol observations without REAPER or extension checks",
            command=(
                python,
                "scripts/test-mcp-clients.py",
                "--synthetic",
                "--evidence-dir",
                str(scratch / "mcp-clients"),
            ),
            timeout=300,
            blocked_exit_codes=(2,),
            requires=(
                "file:scripts/test-mcp-clients.py",
                "release-binary",
                "python-module:mcp",
                "command:node",
                "dir:tests/fixtures/mcp-clients/typescript",
            ),
        ))
        checks.append(Check(
            id="artifact.worker-smoke",
            category="conditional-artifact",
            description="ART-03 direct worker smoke with synthetic samples and a shared private evidence root",
            command=(
                python,
                "tests/fixtures/native-provisioning/worker_driver_reuse.py",
                "--binary",
                str(release_binary_path()),
                "--bridge-dir",
                str(scratch / "artifact-worker"),
                "--report",
                str(scratch / "artifact-worker-report.json"),
            ),
            timeout=180,
            requires=(
                "file:scripts/artifact_worker_driver.py",
                "file:tests/fixtures/native-provisioning/worker_driver_reuse.py",
                "release-binary",
            ),
        ))

    return checks


def selected_checks(
    checks: Sequence[Check],
    pattern: Optional[str],
) -> List[Check]:
    if not pattern:
        return list(checks)
    needle = pattern.lower()
    return [
        check for check in checks
        if needle in check.id.lower()
        or needle in check.category.lower()
        or needle in check.description.lower()
    ]


def write_summary(path: Optional[str], summary: Dict[str, Any]) -> None:
    text = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    if path:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    sys.stdout.write(text)


def run_registry(args: argparse.Namespace, scratch: Path) -> int:
    lua_path, lua_version = find_lua()
    release = release_binary_path()
    checks = selected_checks(
        build_checks(
            lua_path=lua_path,
            scratch=scratch,
            include_conditional=args.include_conditional,
        ),
        args.filter,
    )
    if not checks:
        summary = {
            "schema_version": SCHEMA_VERSION,
            "kind": "mcp_reaper_offline_acceptance",
            "status": STATUS_FAILED,
            "exit_code": EXIT_FAILED,
            "counts": {
                "total": 0,
                STATUS_PASSED: 0,
                STATUS_FAILED: 0,
                STATUS_BLOCKED: 0,
            },
            "error": f"no checks match {args.filter!r}",
            "checks": [],
        }
        write_summary(args.summary, summary)
        print(f"test-offline: no checks match {args.filter!r}", file=sys.stderr)
        return EXIT_FAILED

    base_environment = clean_environment(scratch)
    if lua_path:
        base_environment["LUA"] = lua_path
        base_environment["MCP_REAPER_LUA"] = lua_path
    base_environment["MCP_REAPER_OFFLINE_ACCEPTANCE"] = "1"

    if args.list:
        listing = {
            "schema_version": SCHEMA_VERSION,
            "kind": "mcp_reaper_offline_registry",
            "lua": {"path": lua_path, "version": lua_version},
            "checks": [
                check.as_json(missing_prerequisites(
                    check, lua_path=lua_path, release_binary=release,
                    lua_version=lua_version,
                ))
                for check in checks
            ],
        }
        write_summary(args.summary, listing)
        return EXIT_PASS

    started_utc = utc_now()
    started = time.monotonic()
    records = []
    for index, check in enumerate(checks, 1):
        if not args.quiet:
            print(f"[{index}/{len(checks)}] {check.id}", file=sys.stderr, flush=True)
        record = run_check(
            check,
            lua_path=lua_path,
            release_binary=release,
            base_environment=base_environment,
            diagnostic_lines=args.diagnostic_lines,
            diagnostic_bytes=args.diagnostic_bytes,
            lua_version=lua_version,
        )
        records.append(record)
        if not args.quiet:
            print(
                f"    {record['status']} ({record['duration_seconds']:.3f}s)",
                file=sys.stderr,
                flush=True,
            )

    duration = round(time.monotonic() - started, 3)
    counts = {
        "total": len(records),
        STATUS_PASSED: sum(record["status"] == STATUS_PASSED for record in records),
        STATUS_FAILED: sum(record["status"] == STATUS_FAILED for record in records),
        STATUS_BLOCKED: sum(record["status"] == STATUS_BLOCKED for record in records),
    }
    code = decide_exit(records)
    status = (
        STATUS_FAILED if counts[STATUS_FAILED]
        else STATUS_BLOCKED if counts[STATUS_BLOCKED]
        else STATUS_PASSED
    )
    attach_failure_logs(records, args.summary)
    summary = {
        "schema_version": SCHEMA_VERSION,
        "kind": "mcp_reaper_offline_acceptance",
        "started_utc": started_utc,
        "finished_utc": utc_now(),
        "duration_seconds": duration,
        "root": str(ROOT),
        "lua": {"path": lua_path, "version": lua_version},
        "filter": args.filter,
        "include_conditional": args.include_conditional,
        "status": status,
        "exit_code": code,
        "counts": counts,
        "failed": [record["id"] for record in records if record["status"] == STATUS_FAILED],
        "blocked": [record["id"] for record in records if record["status"] == STATUS_BLOCKED],
        "checks": [public_record(record) for record in records],
    }
    write_summary(args.summary, summary)
    return code


def fake_check(
    identifier: str,
    *,
    exit_code: int,
    requires: Tuple[str, ...] = (),
    stdout: str = "",
    blocked_exit_codes: Tuple[int, ...] = (2,),
    timeout: float = 30.0,
    script: Optional[str] = None,
) -> Check:
    if script is None:
        script = (
            "import sys\n"
            f"sys.stdout.write({stdout!r})\n"
            f"raise SystemExit({exit_code})\n"
        )
    return Check(
        id=identifier,
        category="self-test",
        description="controlled fake command",
        command=(sys.executable or "python3", "-c", script),
        timeout=timeout,
        blocked_exit_codes=blocked_exit_codes,
        requires=requires,
    )


def run_self_test(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-offline-self-test-") as temporary:
        scratch = Path(temporary)
        environment = clean_environment(scratch)
        lua_path, lua_version = find_lua()
        release = release_binary_path()
        cases = [
            fake_check("fake.pass", exit_code=0, stdout="fake pass\n"),
            fake_check("fake.blocked", exit_code=2, stdout="fake blocked\n"),
            fake_check("fake.failed", exit_code=3, stdout="fake failed\n"),
            fake_check("fake.unclassified-two", exit_code=2, blocked_exit_codes=(),
                       stdout="fake usage or assertion failure\n"),
            fake_check("fake.missing", exit_code=0, requires=("file:not-present.invalid",)),
            fake_check("fake.diagnostics", exit_code=4, stdout=("line\n" * 200)),
            fake_check(
                "fake.timeout",
                exit_code=0,
                timeout=0.2,
                script="import time\ntime.sleep(5)\n",
            ),
            fake_check(
                "fake.log-capture",
                exit_code=3,
                script=(
                    "import sys\n"
                    "sys.stdout.write(\"thread 'main' panicked at src/lib.rs:1:1\\n\")\n"
                    "sys.stdout.write('noise line\\n' * 200)\n"
                    "sys.stderr.write('warning: final tail\\n')\n"
                    "raise SystemExit(3)\n"
                ),
            ),
        ]
        records = [
            run_check(
                check,
                lua_path=lua_path,
                release_binary=release,
                base_environment=environment,
                diagnostic_lines=5,
                diagnostic_bytes=200,
                lua_version=lua_version,
            )
            for check in cases
        ]
        by_id = {record["id"]: record for record in records}
        expected = {
            "fake.pass": STATUS_PASSED,
            "fake.blocked": STATUS_BLOCKED,
            "fake.failed": STATUS_FAILED,
            "fake.unclassified-two": STATUS_FAILED,
            "fake.missing": STATUS_BLOCKED,
            "fake.diagnostics": STATUS_FAILED,
            "fake.timeout": STATUS_FAILED,
            "fake.log-capture": STATUS_FAILED,
        }
        failures = []
        for identifier, status in expected.items():
            actual = by_id[identifier]["status"]
            if actual != status:
                failures.append(f"{identifier}: expected {status}, got {actual}")
        if not by_id["fake.diagnostics"]["diagnostics_truncated"]:
            failures.append("fake.diagnostics did not report truncation")
        if len(by_id["fake.diagnostics"]["diagnostics"]) > 5:
            failures.append("fake.diagnostics exceeded the bounded line count")
        if decide_exit([by_id["fake.pass"]]) != EXIT_PASS:
            failures.append("all-pass exit code is not zero")
        if decide_exit([by_id["fake.blocked"]]) != EXIT_BLOCKED:
            failures.append("blocked-only exit code is not two")
        if decide_exit([by_id["fake.blocked"], by_id["fake.failed"]]) != EXIT_FAILED:
            failures.append("failed plus blocked exit code is not one")

        # Registry checks that read a release binary themselves must receive the
        # same CARGO_TARGET_DIR-aware path used to decide their prerequisite.
        previous_target = os.environ.get("CARGO_TARGET_DIR")
        os.environ["CARGO_TARGET_DIR"] = str(scratch / "custom-target")
        try:
            registry = {
                check.id: check
                for check in build_checks(
                    lua_path=lua_path, scratch=scratch, include_conditional=False
                )
            }
        finally:
            if previous_target is None:
                os.environ.pop("CARGO_TARGET_DIR", None)
            else:
                os.environ["CARGO_TARGET_DIR"] = previous_target
        expected_binary = str(
            scratch / "custom-target" / "release" /
            ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
        )
        for identifier, variable in (
            ("build-provenance", "MCP_REAPER_BUILD_PROVENANCE_BINARY"),
            ("native-provisioning", "MCP_REAPER_STATIC_BINARY"),
        ):
            if registry[identifier].env.get(variable) != expected_binary:
                failures.append(
                    f"{identifier} does not pass its CARGO_TARGET_DIR release binary"
                )

        capture = by_id["fake.log-capture"]
        if capture["exit_code"] != 3:
            failures.append("fake.log-capture lost its nonzero exit code")
        if not any("panicked" in line for line in capture["diagnostics"]):
            failures.append("failure diagnostics did not surface the stdout panic line")

        approved = scratch / "approved"
        approved.mkdir()
        summary_path = approved / "self-test.json"
        attach_failure_logs(records, str(summary_path))
        raw_logs = capture.get("raw_logs")
        if not isinstance(raw_logs, dict):
            failures.append("failure logs were not retained for a failed check")
        else:
            try:
                stdout_log = approved / raw_logs["stdout"]["path"]
                stderr_log = approved / raw_logs["stderr"]["path"]
                stdout_text = stdout_log.read_text(encoding="utf-8")
                stderr_text = stderr_log.read_text(encoding="utf-8")
            except (KeyError, OSError) as error:
                failures.append(f"failure log paths are incomplete: {error}")
            else:
                if "panicked" not in stdout_text:
                    failures.append("raw stdout log did not retain the panic line")
                if "warning: final tail" not in stderr_text:
                    failures.append("raw stderr log did not retain the warning tail")
                if not str(stdout_log.resolve()).startswith(str(approved.resolve()) + os.sep):
                    failures.append("failure log escaped the summary parent directory")
                if raw_logs["stdout"]["sha256"] != hashlib.sha256(stdout_log.read_bytes()).hexdigest():
                    failures.append("raw stdout log digest is incorrect")

        self_test = {
            "schema_version": SCHEMA_VERSION,
            "kind": "mcp_reaper_offline_runner_self_test",
            "status": STATUS_FAILED if failures else STATUS_PASSED,
            "checks": [public_record(record) for record in records],
        }
        if failures:
            self_test["failures"] = failures
            write_summary(args.summary, self_test)
            for failure in failures:
                print(f"self-test: {failure}", file=sys.stderr)
            return EXIT_FAILED
        write_summary(args.summary, self_test)
        return EXIT_PASS


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Conditional MCP client checks use MCP_REAPER_PYTHON_CLIENT when set; "
            "otherwise they inspect the interpreter running this runner. Run the "
            "runner with the pinned client interpreter or export that variable to "
            "reuse its package environment."
        ),
    )
    parser.add_argument("--list", action="store_true",
                        help="print the selected registry, prerequisite state and exit")
    parser.add_argument("--self-test", action="store_true",
                        help="exercise the runner against controlled fake commands")
    parser.add_argument("--filter", help="only run checks whose id, category or description contains this text")
    parser.add_argument("--include-conditional", action="store_true",
                        help="also include checks that require a release build or SDK packages")
    parser.add_argument("--summary", help="also write the machine-readable summary to this path")
    parser.add_argument("--quiet", action="store_true", help="suppress progress lines on stderr")
    parser.add_argument("--diagnostic-lines", type=int, default=DEFAULT_DIAGNOSTIC_LINES,
                        help=f"maximum diagnostic lines per check (default {DEFAULT_DIAGNOSTIC_LINES})")
    parser.add_argument("--diagnostic-bytes", type=int, default=DEFAULT_DIAGNOSTIC_BYTES,
                        help=f"maximum diagnostic bytes per check (default {DEFAULT_DIAGNOSTIC_BYTES})")
    args = parser.parse_args(argv)
    if args.diagnostic_lines < 1 or args.diagnostic_bytes < 1:
        parser.error("diagnostic bounds must be positive")
    if args.self_test:
        return run_self_test(args)

    # Windows fixture trees nest transaction ids and 64-character stage names;
    # a short runner root keeps their absolute paths inside MAX_PATH.
    prefix = "mro-" if os.name == "nt" else "mcp-reaper-offline-"
    with tempfile.TemporaryDirectory(prefix=prefix) as temporary:
        return run_registry(args, Path(temporary))


if __name__ == "__main__":
    raise SystemExit(main())
