#!/usr/bin/env python3
"""Offline regression tests for private startup identity, diagnostics and publication.

The only launcher used here is the real ``scripts/test-runtime.py::launch_host``.
Its executable is a controlled fake Python child in ``tests/fixtures/startup-evidence``;
no REAPER, native host, network, publication, or user profile is used.
The executable can run a Lua REAPER API stub with real startup/bridge scripts;
the launcher's real ``OwnedProcess`` always controls cleanup.

Exit codes: 0 all checks pass, 1 assertion/regression failure,
2 only a missing local module/API prerequisite.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import traceback
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_PATH = ROOT / "scripts/test-runtime.py"
ISOLATION_PATH = ROOT / "scripts/test-runtime-isolation.py"
FAKE_SOURCE = ROOT / "tests/fixtures/startup-evidence/fake_reaper.py"
LUA_FIXTURE = FAKE_SOURCE.with_name("reaper_api.lua")
SECRET = "startup-evidence-secret-do-not-capture"
RUN_ID = "startup-evidence-run"
# A Windows fake executable is a .cmd shim and must start cmd.exe + Python
# before it can publish its controlled logs.  The window is still far shorter
# than the fake child's 30 s sleep, so an injected timeout is deterministic.
TIMEOUT_SECONDS = 3.0 if os.name == "nt" else 0.1


class MissingAPI(RuntimeError):
    pass


class Failure(AssertionError):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


def load_module(name, path):
    try:
        path.stat()
    except FileNotFoundError as error:
        raise MissingAPI(f"Missing local harness module: {path}") from error
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_harnesses(runtime_path, isolation_path):
    loaded_runtime = load_module("startup_evidence_runtime", runtime_path)
    loaded_isolation = load_module("startup_evidence_isolation", isolation_path)
    return loaded_runtime, getattr(loaded_runtime, "common", None), loaded_isolation


REQUIRED_RUNTIME = ("launch_host", "provision_private_bridge")
REQUIRED_ISO = ("native_run", "classify_isolation_outcome", "archive_startup_diagnostics",
                "STARTUP_TIMEOUT_SECONDS", "STARTUP_DIAGNOSTIC_FILES")
REQUIRED_COMMON = ("write_evidence", "write_native_run", "prepare_profile",
                   "host_target", "sha256_file")


def missing_apis():
    missing = []
    for name in REQUIRED_RUNTIME:
        if not hasattr(runtime, name):
            missing.append({"kind": "api", "name": name, "module": "test-runtime.py"})
    for name in REQUIRED_ISO:
        if not hasattr(iso, name):
            missing.append({"kind": "api", "name": name, "module": "test-runtime-isolation.py"})
    for name in REQUIRED_COMMON:
        if not hasattr(common, name):
            missing.append({"kind": "api", "name": name, "module": "test-runtime.py:common"})
    launcher = getattr(runtime, "launch_host", None)
    if launcher is not None:
        try:
            signature = inspect.signature(launcher)
            if "startup_timeout" not in signature.parameters:
                missing.append({"kind": "api-parameter", "name": "startup_timeout",
                                "module": "test-runtime.py:launch_host"})
        except (TypeError, ValueError):
            pass
    return missing


def write_fake_executable(directory):
    directory = Path(directory)
    if os.name == "nt":
        # CreateProcess cannot execute a shebang script (WinError 193). Use a
        # command shim that forwards the launcher's REAPER-style arguments to
        # the same controlled fake Python child.
        interpreter = getattr(sys, "_base_executable", None) or sys.executable
        shutil.copy2(FAKE_SOURCE, directory / "fake_reaper.py")
        executable = directory / "fake-reaper.cmd"
        executable.write_text(
            "@echo off\r\n"
            f"\"{interpreter}\" \"%~dp0fake_reaper.py\" %*\r\n",
            encoding="utf-8",
        )
        return executable
    executable = directory / "fake-reaper"
    shutil.copy2(FAKE_SOURCE, executable)
    executable.chmod(0o700)
    return executable


def json_document(path):
    path = Path(path)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


MAX_DIAGNOSTIC_BYTES = 65536
MAX_TOTAL_READ = 1024 * 1024


class UnboundedRead(RuntimeError):
    pass


class GuardedBinaryFile:
    def __init__(self, file, path):
        self._file = file
        self._path = path
        self._total = 0

    def read(self, size=-1):
        if size is None or size < 0 or size > MAX_DIAGNOSTIC_BYTES:
            raise UnboundedRead(
                f"unbounded read from {self._path}: size={size!r}; "
                f"the startup archive must request a bounded read")
        self._total += size
        if self._total > MAX_TOTAL_READ:
            raise UnboundedRead(
                f"excessive diagnostic read from {self._path}: {self._total} bytes")
        return self._file.read(size)

    def __getattr__(self, name):
        return getattr(self._file, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self._file.__exit__(*args)


@contextlib.contextmanager
def bounded_read_guard(watched_root):
    """Test-boundary guard: reject unbounded/excessive reads of diagnostic files."""
    root = Path(watched_root).resolve()
    original_open = Path.open
    original_os_read = os.read

    def guarded_open(path, mode="r", *args, **kwargs):
        file = original_open(path, mode, *args, **kwargs)
        if "r" in mode and "b" in mode:
            try:
                resolved = Path(path).resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                return file
            return GuardedBinaryFile(file, path)
        return file

    def guarded_os_read(fd, size):
        if size is None or size < 0 or size > MAX_DIAGNOSTIC_BYTES:
            raise UnboundedRead(f"unbounded os.read(fd={fd}, size={size!r})")
        return original_os_read(fd, size)

    with mock.patch.object(Path, "open", guarded_open), \
            mock.patch.object(os, "read", guarded_os_read):
        yield


def sparse_archive_guard_case(base):
    """Exercise the real archive routine with sparse/hostile files under a read guard."""
    resource = Path(base) / "archive-guard"
    resource.mkdir()
    sparse = resource / "startup.log"
    with sparse.open("wb") as stream:
        stream.truncate(5 * 1024 * 1024 * 1024)
    (resource / "reaper.log").write_text("bounded guard reaper log\n", encoding="utf-8")
    outside = Path(base) / "outside-secret.log"
    outside.write_text("OUTSIDE_PRIVATE_SECRET\n", encoding="utf-8")
    symlink_created = True
    try:
        (resource / "startup-error").symlink_to(outside)
    except (OSError, NotImplementedError):
        # Unprivileged Windows hosts cannot create symlinks. A directory is
        # still a hostile non-regular diagnostic entry that must be rejected.
        symlink_created = False
        (resource / "startup-error").mkdir()
    if os.name == "posix":
        os.mkfifo(resource / "probe-started")
    else:
        # Windows has no filesystem FIFO. A directory exercises the same
        # "not a regular file" guard without relying on named-pipe paths that
        # cannot live under the private resource directory.
        (resource / "probe-started").mkdir()
    evidence = Path(base) / "archive-guard-evidence"
    evidence.mkdir()
    result = {}

    # Prove the guard detects the old read_bytes() pattern, before exercising the
    # real archive routine. This is not enough to check the output size alone.
    old_read_rejected = False
    with bounded_read_guard(resource):
        try:
            sparse.read_bytes()
        except UnboundedRead:
            old_read_rejected = True
    require(old_read_rejected,
            "the unbounded-read guard did not reject the old read_bytes() pattern")

    def run_archive():
        with bounded_read_guard(resource):
            summary, entries = iso.archive_startup_diagnostics(
                evidence, "guard-run", resource)
        result["summary"] = summary
        result["entries"] = entries

    thread = threading.Thread(target=run_archive)
    thread.start()
    thread.join(timeout=10)
    require(not thread.is_alive(), "the real archive routine hung on a FIFO or sparse file")
    require("entries" in result, "the real archive routine did not complete under the read guard")
    entries = result["entries"]
    original_size = sparse.stat().st_size
    require(entries["startup.log"]["exists"] is True, "sparse startup.log was not archived")
    require(entries["startup.log"]["bytes"] == original_size,
            f"archived original size {entries['startup.log'].get('bytes')} != fstat {original_size}")
    require(entries["startup.log"]["truncated"] is True,
            "a 5 GiB sparse log was not marked truncated")
    reference = dict(entries["startup.log"]["reference"])
    reference["bytes"] = entries["startup.log"]["retained_bytes"]
    path, retained = resolve_ref(reference, evidence)
    require(retained <= MAX_DIAGNOSTIC_BYTES,
            f"retained diagnostic {retained} > {MAX_DIAGNOSTIC_BYTES}")
    require(common.sha256_file(path) == reference.get("sha256"),
            "retained diagnostic digest does not match its reference")
    fifo_entry = entries.get("probe-started") or {}
    require(fifo_entry.get("exists") is False or fifo_entry.get("unsafe"),
            "FIFO probe-started neither explicit-missing nor explicit-unsafe")
    require("reference" not in fifo_entry, "FIFO probe-started content was archived")
    symlink_entry = entries.get("startup-error") or {}
    require(symlink_entry.get("exists") is True and symlink_entry.get("unsafe"),
            f"hostile startup-error was not rejected as unsafe: {symlink_entry!r}")
    if symlink_created:
        require(symlink_entry.get("unsafe") == "symbolic link",
                f"symlinked startup-error was not rejected as unsafe: {symlink_entry!r}")
    require("reference" not in symlink_entry, "symlinked startup-error was archived")
    return {"original_size": original_size, "retained": retained,
            "truncated": entries["startup.log"]["truncated"],
            "missing_or_unsafe": sorted(
                name for name, entry in entries.items()
                if not entry.get("exists") or entry.get("unsafe"))}


def normalized_name(value):
    text = str(value).replace("\\", "/")
    return text.rsplit("/", 1)[-1]


STARTUP_NAMES = ("startup.log", "reaper.log", "startup-error", "probe-started",
                 "ready", "bootstrap-started")


def merge_diag(value, files, missing, bounded):
    """Accept a bounded set of H-owned diagnostic shapes without copying an archiver."""
    if value is None:
        return
    if isinstance(value, list):
        for row in value:
            merge_diag(row, files, missing, bounded)
        return
    if not isinstance(value, dict):
        return
    for key in ("files", "logs", "refs", "artifacts", "entries", "startup_files"):
        if key in value:
            merge_diag(value[key], files, missing, bounded)
    for key in ("missing", "absent", "unavailable"):
        if isinstance(value.get(key), list):
            for item in value[key]:
                missing.append(normalized_name(item.get("name", item) if isinstance(item, dict) else item))
    for key in ("bounded", "bound", "truncation", "limits"):
        if isinstance(value.get(key), dict):
            bounded.update(value[key])
    for key in ("truncated", "original_bytes", "tail_bytes", "retained_bytes",
                "max_bytes", "max_lines"):
        if key in value:
            bounded[key] = value[key]
    if isinstance(value.get("name"), str) and ("path" in value or "sha256" in value):
        files[normalized_name(value["name"])] = value
        return
    for key, row in value.items():
        name = normalized_name(key)
        if name not in STARTUP_NAMES:
            continue
        if isinstance(row, dict) and "exists" in row:
            if not row.get("exists"):
                missing.append(name)
                continue
            reference = row.get("reference") or {}
            if isinstance(reference, dict) and reference.get("path"):
                item = dict(reference)
                item["truncated"] = bool(row.get("truncated"))
                if row.get("truncated"):
                    item["original_bytes"] = row.get("bytes")
                elif isinstance(row.get("bytes"), int):
                    item["bytes"] = row["bytes"]
                files[name] = item
            continue
        if isinstance(row, dict) and ("path" in row or "sha256" in row):
            files[name] = row


def extract_diagnostics(documents):
    """Find the H-owned startup diagnostic block in primary/report/native records."""
    for document in documents:
        if not isinstance(document, dict):
            continue
        for key in ("startup_files", "startup_diagnostics", "startup_evidence",
                    "startup_logs", "diagnostics", "startup", "files", "logs"):
            if key not in document:
                continue
            files, missing, bounded = {}, [], {}
            merge_diag(document[key], files, missing, bounded)
            if files or missing or bounded:
                return {"source": key, "files": files, "missing": missing, "bounded": bounded}
    return None


def resolve_ref(ref, evidence_root):
    require(isinstance(ref, dict), f"diagnostic reference is not an object: {ref!r}")
    path_text = ref.get("path")
    require(isinstance(path_text, str) and path_text, f"diagnostic reference has no path: {ref!r}")
    path = Path(path_text)
    if not path.is_absolute():
        path = Path(evidence_root) / path
    require(path.is_file(), f"archived diagnostic file is absent: {path}")
    recorded_bytes = ref.get("bytes", ref.get("size"))
    if recorded_bytes is None and ref.get("truncated"):
        original = ref.get("original_bytes")
        require(isinstance(original, int) and original > path.stat().st_size,
                f"truncated diagnostic has no bounded original byte metadata: {ref!r}")
        recorded_bytes = path.stat().st_size
    require(isinstance(recorded_bytes, int) and recorded_bytes >= 0,
            f"diagnostic reference has no byte size: {ref!r}")
    require(path.stat().st_size == recorded_bytes,
            f"diagnostic byte size differs for {path}: {path.stat().st_size} != {recorded_bytes}")
    digest = ref.get("sha256")
    require(isinstance(digest, str) and len(digest) == 64, f"diagnostic digest is missing: {ref!r}")
    actual = common.sha256_file(path)
    require(actual == digest, f"diagnostic digest differs for {path}")
    return path, recorded_bytes


def assert_no_secret(documents):
    text = json.dumps(documents, sort_keys=True)
    require(SECRET not in text, "the archived diagnostics serialized a secret environment value")
    candidates = [
        Path.home() / "Library/Application Support/REAPER",
        Path.home() / ".config/REAPER",
        Path(os.environ.get("APPDATA", Path.home())) / "REAPER",
    ]
    for profile in candidates:
        require(str(profile) not in text,
                f"the archived diagnostics serialized a primary profile path: {profile}")
    require("MCP_STARTUP_EVIDENCE_SECRET" not in text,
            "the archived diagnostics serialized an environment key")


def check_startup_script(scratch):
    script = Path(scratch) / "start-bridge.lua"
    require(script.is_file(), "launch_host did not create start-bridge.lua")
    text = script.read_text(encoding="utf-8")
    normalized = text.replace("\\\\", "/").replace("\\", "/")
    require("loadfile" in text and "tests/fixtures/reaper_probe.lua" in normalized
            and "nonce" in text,
            "the generated startup script does not invoke the launch-bound probe")
    require(SECRET not in text, "the generated startup script contains the secret")


def direct_launch_case(mode):
    base = Path(tempfile.mkdtemp(prefix="mcp-reaper-startup-direct-"))
    try:
        executable = write_fake_executable(base)
        scratch = base / "host"
        spool = base / "bridge"
        error = None
        started = time.monotonic()
        with mock.patch.dict(os.environ, {
            "STARTUP_EVIDENCE_MODE": mode,
            "MCP_STARTUP_EVIDENCE_SECRET": SECRET,
        }, clear=False), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                with runtime.launch_host(str(executable), scratch, spool,
                                         startup_timeout=TIMEOUT_SECONDS, grace_seconds=0.2):
                    raise Failure("fake host unexpectedly became ready")
            except Failure:
                raise
            except Exception as caught:
                error = caught
        require(error is not None, "launch_host did not raise for the fake startup failure")
        require(isinstance(error, RuntimeError), f"unexpected startup exception: {error!r}")
        require("did not write ready" in str(error), f"original timeout message missing: {error}")
        require(str(TIMEOUT_SECONDS) in str(error), f"injected timeout missing from message: {error}")
        owned = getattr(error, "owned_process", None)
        require(owned is not None, "launch_host did not expose the owned process")
        disposition = owned.disposition or owned.terminate(grace_seconds=0.2)
        require(disposition.get("cleanup") == "confirmed",
                f"owned cleanup was not confirmed: {disposition!r}")
        require((Path(scratch) / "reaper.log").is_file(), "reaper.log was not captured")
        require("controlled startup failure" in (Path(scratch) / "reaper.log").read_text(
            encoding="utf-8", errors="replace"), "controlled reaper.log content missing")
        if mode == "basic":
            require(not (Path(scratch) / "ready").exists(), "fake host wrote ready")
            require(not (Path(scratch) / "probe-started").exists(),
                    "basic fixture unexpectedly wrote probe-started")
            require(not (Path(scratch) / "startup-error").exists(),
                    "basic fixture unexpectedly wrote startup-error")
        if mode == "marker_only":
            require((scratch / "ready").is_file() and (scratch / "probe-started").is_file(),
                    "the fake child did not publish its misleading markers")
            require(not (scratch / "fixture-approval.json").exists(), "markers authorized a fixture edit")
        check_startup_script(scratch)
        if started is not None:
            require(time.monotonic() - started < 5.0, "injected startup timeout was not short")
        return {"error": str(error), "cleanup": disposition}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def fixture_handshake_case():
    lua = shutil.which("lua")
    if lua is None or os.name != "posix":
        raise MissingAPI("POSIX and Lua are required for the in-host startup fixture")
    results = {}
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-startup-handshake-") as directory:
        base = Path(directory)
        executable = write_fake_executable(base)
        heartbeat = ROOT / "tests/fixtures/isolation_probe.lua"
        environment = {"STARTUP_EVIDENCE_LUA": lua, "STARTUP_EVIDENCE_LUA_DRIVER": str(LUA_FIXTURE)}

        def launch(mode, scratch, spool, *, phases=None, preserve_profile=False):
            return runtime.launch_host(
                executable, scratch, spool, fixtures=(heartbeat,), phase_log=phases,
                preserve_profile=preserve_profile, startup_timeout=5, grace_seconds=0.2,
                env_extra={**environment, "STARTUP_EVIDENCE_MODE": mode})

        for mode, expected in (
                ("lua_wrong_ini", "active REAPER ini"),
                ("lua_wrong_resource", "active REAPER resource"),
                ("lua_wrong_project", "active REAPER project"),
                ("lua_wrong_bridge_project", "active REAPER bridge project"),
                ("lua_wrong_session", "manifest does not match"),
                ("lua_wrong_approval", "Startup approval does not match")):
            scratch = base / mode
            phases = common.PhaseLog()
            phases.record("prepare", "offline fixture")
            failure = None
            try:
                with launch(mode, scratch, base / (mode + "-spool"), phases=phases):
                    raise Failure("the mismatched launch unexpectedly became ready")
            except RuntimeError as error:
                failure = error
            require(failure and expected in str(failure), (mode, expected, failure))
            require(failure.owned_process.disposition["cleanup"] == "confirmed", mode)
            require([row["phase"] for row in phases.events] == ["prepare", "spawn"], phases.events)
            for name in ("fixture-edits", "heartbeat.jsonl", "ready", "probe-started"):
                require(not (scratch / name).exists(), f"{mode} wrote {name} without authorization")
            results[mode] = "rejected before fixture edit"

        scratch = base / "verified"
        profile_hash = None
        identities = []
        for attempt in ("first", "restart"):
            (scratch / "fixture-edits").unlink(missing_ok=True)
            with launch("lua_verified", scratch, base / attempt, preserve_profile=bool(profile_hash)) as host:
                require(host.identity["process_id"] == host.process.pid and runtime.is_live_startup_child(host.process),
                        "accepted launch did not bind the retained child")
                require(host.identity["project"] == str(host.project) and host.identity["ini"] == str(host.profile)
                        and host.identity["resource"] == str(host.resource_path),
                        "in-host paths differ from the private launch")
                require((scratch / "fixture-edits").read_text().splitlines() == ["tempo", "track", "track_name"],
                        "the real fixture did not edit the verified project once")
                require((scratch / "heartbeat.jsonl").is_file(), "the verified isolation fixture did not run")
                require([row["phase"] for row in host.phases.events] == [
                    "prepare", "spawn", "profile_loaded", "probe_started", "bridge_registered"],
                    host.phases.events)
                if profile_hash:
                    require(host.profile_unchanged() and profile_hash == common.sha256_file(host.profile),
                            "the verified restart rewrote its private INI")
                profile_hash = common.sha256_file(host.profile)
                identities.append((host.process.pid, host.identity["session_id"]))
            require(host.process.disposition["cleanup"] == "confirmed", attempt)
        require(identities[0][0] != identities[1][0] and identities[0][1] != identities[1][1],
                "restart reused the first process/session identity")
        results["verified_restart"] = "passed private handshake with a new owned process and session"
    return results


def fake_provision(resource, binary, **kwargs):
    """Boundary fake for native_run's provisioning lookup.

    It owns only a throwaway module tree. The real launch_host, archive writer,
    native_run publication and OwnedProcess cleanup remain active. The fake
    binary is never passed to the real installer and carries no trusted marker.
    """
    resource = Path(resource)
    resource.mkdir(mode=0o700, parents=True, exist_ok=True)
    module = resource / "Scripts/mcp-reaper"
    module.mkdir(parents=True, exist_ok=True)
    bridge = module / "mcp_reaper_bridge.lua"
    bridge.write_text("return {}\n", encoding="utf-8")
    manifest = module / "artifact-worker.json"
    manifest.write_text("{}\n", encoding="utf-8")
    worker = module / "bin" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
    worker.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(binary, worker)
    receipt = resource / ".mcp-reaper/artifact-worker-receipt.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text("{}\n", encoding="utf-8")
    return {
        "module_dir": module, "manifest": manifest, "worker": worker, "receipt": receipt,
        "version": "startup-evidence", "target": common.host_target(),
        "source_commit": None, "install_id": "startup-evidence-install",
        "resource_identity": "startup-evidence-resource",
        "companion": {"state": "fixture"},
    }


def fixture_build_record(binary, *, version=None, target=None):
    """Only replaces binary extraction; bind the actual bytes of the inert test executable."""
    digest = common.sha256_file(binary)
    return {"schema_version": 1, "version": version or "startup-evidence",
            "target": target or common.host_target(), "binary_sha256": digest,
            "source": {"kind": "git-worktree-sha256-v2", "sha256": digest,
                       "base_commit": None, "dirty": True}}


def fake_read_build_identity(binary, *, version=None, target=None):
    record = fixture_build_record(binary, version=version, target=target)
    return {
        "binary_sha256": record.pop("binary_sha256"),
        "binary_bytes": Path(binary).stat().st_size,
        "embedded_build_identity": record,
        "base_commit": None,
    }


def native_case(mode):
    base = Path(tempfile.mkdtemp(prefix="mcp-reaper-startup-native-"))
    try:
        guard_result = sparse_archive_guard_case(base) if mode == "oversize" else None
        executable = write_fake_executable(base)
        binary = base / "mcp-reaper-fixture"
        binary.write_text("fixture binary is never executed\n", encoding="utf-8")
        evidence = base / "evidence"
        evidence.mkdir()
        registration = base / "local-registration"
        registration.mkdir()
        license_source = registration / "reaper-license.rk"
        license_source.write_bytes(SECRET.encode())
        ini_source = registration / "reaper-reginfo2.ini"
        ini_source.write_bytes(b"fixture source INI")
        scratch = base / "isolation-scratch"
        license_copy = scratch / "host" / license_source.name
        existing_ini = scratch / "host" / ini_source.name
        restart_observed = []
        restart = iso.restart_attempt
        allocate = tempfile.mkdtemp

        def allocate_scratch(*args, **kwargs):
            if kwargs.get("prefix") == "mcp-reaper-isolation-":
                scratch.mkdir()
                return str(scratch)
            return allocate(*args, **kwargs)

        def provision(resource, *, binary):
            result = fake_provision(resource, binary=binary)
            existing_ini.write_bytes(b"pre-existing private fixture INI")
            return result

        def observe_restart(*args, **kwargs):
            require(license_copy.is_file(), "registration was removed before the restart")
            result = restart(*args, **kwargs)
            require(license_copy.is_file(), "registration was removed during the restart")
            restart_observed.append(True)
            return result

        args = SimpleNamespace(evidence_dir=evidence, reaper=str(executable), binary=binary)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(iso.tempfile, "mkdtemp", allocate_scratch))
            stack.enter_context(mock.patch.object(iso, "restart_attempt", observe_restart))
            stack.enter_context(mock.patch.object(iso, "STARTUP_TIMEOUT_SECONDS", TIMEOUT_SECONDS))
            stack.enter_context(mock.patch.object(iso, "SHUTDOWN_GRACE_SECONDS", 0.2))
            stack.enter_context(mock.patch.object(iso.runtime, "provision_private_bridge",
                                                  provision))
            stack.enter_context(mock.patch.object(iso.runtime, "read_build_identity",
                                                   fake_read_build_identity))
            stack.enter_context(mock.patch.object(iso.common.qualification, "executable_build_record",
                                                   fixture_build_record))
            stack.enter_context(mock.patch.object(common, "default_run_id", lambda: RUN_ID))
            if iso.common is not common:
                stack.enter_context(mock.patch.object(iso.common, "default_run_id",
                                                       lambda: RUN_ID))
            stack.enter_context(mock.patch.dict(os.environ, {
                "STARTUP_EVIDENCE_MODE": mode,
                "MCP_STARTUP_EVIDENCE_SECRET": SECRET,
                "REAPER_RESOURCE_DIR": str(registration),
            }, clear=False))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            exit_code = iso.native_run(args)
        require(restart_observed == [True], "registration lifetime was not verified through restart")
        require(not license_copy.exists(), "copied registration survived the failed isolation run")
        require(license_source.read_bytes() == SECRET.encode(), "registration source was modified")
        require(ini_source.read_bytes() == b"fixture source INI", "registration INI source was modified")
        require(existing_ini.read_bytes() == b"pre-existing private fixture INI",
                "pre-existing private registration INI was overwritten or deleted")
        run_dir = evidence / "isolation" / RUN_ID
        primary = json_document(run_dir / "primary-failure.json")
        report = json_document(run_dir / "load-report.json")
        native = json_document(evidence / RUN_ID / "native-run.json")
        require(primary is not None, "primary-failure.json was not archived")
        require(report is not None, "load-report.json was not archived")
        require(native is not None, "native-run.json was not archived")
        require(exit_code == 1, f"native_run exit {exit_code}, expected failed primary exit 1")
        require(native.get("state") == "failed", f"native state is not failed: {native!r}")
        require(native.get("cleanup") == "confirmed", f"native cleanup is not confirmed: {native!r}")
        require(report.get("budget_outcome") == "failed", f"report outcome is not failed: {report!r}")
        require(report.get("startup_identity") is None and report.get("isolation_record") is None,
                "The pre-handshake startup failure asserted private isolation")
        require(native["profile_id"] is None and native["attempt"] == "main"
                and native["build_identity"] == fixture_build_record(binary), native)
        restart = json_document(evidence / f"{RUN_ID}-restart" / "native-run.json")
        require(restart["state"] == "failed" and restart["profile_id"] is None
                and restart["attempt"] == "restart" and restart["previous_run_id"] == RUN_ID
                and restart["build_identity"] == native["build_identity"], restart)
        require(primary.get("stage") == "native_run", "primary failure stage is not native_run")
        require(primary.get("exception_type") == "RuntimeError",
                f"primary exception type is {primary.get('exception_type')!r}")
        require("did not write ready" in primary.get("message", ""),
                "primary failure lost the original timeout message")
        require("Traceback" in primary.get("traceback", ""),
                "primary failure lost the original traceback")
        require(primary.get("phase") not in (None, "prepare"), "primary failure has no spawned phase")
        require(primary.get("cleanup_state") == "confirmed",
                f"primary cleanup state is {primary.get('cleanup_state')!r}")
        disposition = primary.get("owned_process_disposition") or {}
        require(disposition.get("cleanup") == "confirmed",
                f"primary owned disposition is not confirmed: {disposition!r}")
        require("did not write ready" in str(report.get("reason", "")),
                "classification/report reason replaced the original startup error")
        classification = str(report.get("classification_reason", ""))
        require(classification, "report has no classification reason")
        require("primary" in classification.lower() or "startup" in classification.lower(),
                f"classification reason does not identify the primary startup failure: {classification!r}")
        require("not confirmed" not in classification.lower(),
                "confirmed cleanup was classified as unconfirmed")
        report_disposition = report.get("process_disposition") or {}
        require(report_disposition.get("cleanup") == "confirmed",
                f"report process disposition is not confirmed: {report_disposition!r}")
        require(native.get("cleanup") == disposition.get("cleanup") == "confirmed",
                "native, report and primary cleanup classifications disagree")
        diagnostics = extract_diagnostics((primary, report, native))
        require(diagnostics is not None,
                "primary failure archived no bounded startup diagnostics")
        files = diagnostics["files"]
        require("reaper.log" in files, "archived diagnostics omit reaper.log")
        require("startup.log" in files or "startup.log" in diagnostics["missing"],
                "archived diagnostics neither retain nor explicitly mark startup.log missing")
        resolved = {}
        for name, ref in files.items():
            resolved[name] = resolve_ref(ref, evidence)
        missing = set(diagnostics["missing"])
        require("ready" in missing, "ready marker is not explicitly reported missing")
        require("ready" not in files, "a readiness marker must never be archived as present")
        if mode == "basic":
            require("startup-error" in missing, "missing startup-error was not explicit")
            require("probe-started" in missing, "missing probe-started was not explicit")
        if mode == "missing_startup":
            require("startup.log" in missing, "missing startup.log was not explicit")
        if mode == "oversize":
            require("reaper.log" in files and "startup.log" in files,
                    "oversize diagnostics omit a bounded log")
            bounded = diagnostics["bounded"]
            for name in ("reaper.log", "startup.log"):
                ref = files[name]
                truncated = ref.get("truncated") is True or bounded.get("truncated") is True
                original = ref.get("original_bytes", bounded.get("original_bytes"))
                retained = resolved[name][1]
                require(truncated, f"{name} was not marked truncated")
                require(isinstance(original, int) and isinstance(retained, int)
                        and original > retained,
                        f"{name} has no bounded original/retained byte metadata")
                retained_bytes = resolved[name][0].read_bytes()
                prefix = (b"fake-reaper: controlled startup failure" if name == "reaper.log"
                          else b"controlled startup log line\n")
                require(retained_bytes.startswith(prefix),
                        f"{name} retained data does not follow the declared prefix policy")
            for key in ("max_bytes", "tail_bytes", "retained_bytes", "max_lines"):
                if key in bounded:
                    require(isinstance(bounded[key], int) and bounded[key] >= 0,
                            f"invalid bounded diagnostic metadata {key}")
        assert_no_secret((primary, report, native))
        return {
            "exit": exit_code, "native": native.get("state"), "cleanup": native.get("cleanup"),
            "report": report.get("budget_outcome"), "diagnostics": diagnostics,
            "primary_phase": primary.get("phase"), "sparse_guard": guard_result,
        }
    finally:
        shutil.rmtree(base, ignore_errors=True)


def run_cases(cases, *, verbose=False):
    results, failures, missing = {}, [], []
    for name, run in cases:
        try:
            results[name] = run()
        except MissingAPI as error:
            missing.append({"case": name, "error": str(error)})
        except Exception as error:
            results[name] = {"error": f"{type(error).__name__}: {error}"}
            failures.append({"case": name, "error": results[name]["error"]})
            if verbose:
                traceback.print_exc()
    report = {"cases": results, "failures": failures}
    if missing:
        report["missing"] = missing
    if failures:
        return 1, dict(report, status="failed")
    if missing:
        return 2, dict(report, status="blocked", reason="missing startup-evidence prerequisite")
    return 0, dict(report, status="passed")


def mixed_case_outcome():
    def blocked():
        raise MissingAPI("fixture unavailable")

    def failed():
        raise Failure("portable regression")

    code, report = run_cases((("blocked_fixture", blocked), ("portable_fixture", failed)))
    require(code == 1 and report["status"] == "failed", report)
    require(report["failures"] == [{"case": "portable_fixture",
                                    "error": "Failure: portable regression"}], report)
    require(report["missing"] == [{"case": "blocked_fixture",
                                   "error": "fixture unavailable"}], report)
    return {"mixed_status": report["status"], "mixed_exit": code}


def load_outcomes():
    with tempfile.TemporaryDirectory(prefix="mre-import-") as directory:
        base = Path(directory)
        available = base / "available.py"
        available.write_text("common = None\n", encoding="utf-8")
        syntax_error = base / "syntax.py"
        syntax_error.write_text("def broken(:\n", encoding="utf-8")
        import_error = base / "import.py"
        import_error.write_text("import nonexistent_startup_evidence_fixture_dependency\n", encoding="utf-8")
        outcomes = {}
        for path, code, status in (
                (base / "missing.py", 2, "blocked"),
                (syntax_error, 1, "failed"),
                (import_error, 1, "failed")):
            exit_code, report = run_cases((("load_local_harnesses",
                                            lambda: load_harnesses(available, path)),))
            require((exit_code, report["status"]) == (code, status), report)
            outcomes[path.stem] = status
    return outcomes


def baseline_linked_log_case():
    with tempfile.TemporaryDirectory(prefix="mre-linked-log-") as directory:
        base = Path(directory)
        outside = base / "outside-private"
        outside.write_bytes(SECRET.encode())
        profile = base / "profile"
        profile.mkdir()
        linked_log = profile / "startup.log"
        try:
            linked_log.symlink_to(outside)
        except (OSError, NotImplementedError):
            try:
                os.link(outside, linked_log)
            except (OSError, NotImplementedError) as error:
                raise MissingAPI(f"Cannot create a symbolic or hard link: {error}") from error
        legitimate_log = profile / "reaper.log"
        legitimate_log.write_bytes(b"L" * (MAX_DIAGNOSTIC_BYTES + 1))
        evidence = base / "evidence"
        with mock.patch.dict(os.environ, {"MCP_REAPER_EVIDENCE_DIR": str(evidence)}), \
                contextlib.redirect_stderr(io.StringIO()), bounded_read_guard(profile):
            common._retain_launch_failure((linked_log, legitimate_log), [])
        retained, = evidence.iterdir()
        require({item.name for item in retained.iterdir()} == {"reaper.log"},
                "baseline retention archived the linked startup log")
        require((retained / "reaper.log").read_bytes() == b"L" * MAX_DIAGNOSTIC_BYTES,
                "baseline retention lost the bounded prefix of an ordinary log")
        require(outside.read_bytes() == SECRET.encode(), "the linked source was modified")
    return {"linked_log_omitted": True, "retained_bytes": MAX_DIAGNOSTIC_BYTES}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    def load():
        global runtime, common, iso
        runtime, common, iso = load_harnesses(RUNTIME_PATH, ISOLATION_PATH)

    code, report = run_cases((("load_local_harnesses", load),), verbose=args.verbose)
    if code:
        print(json.dumps(report, sort_keys=True))
        return code
    missing = missing_apis()
    if missing:
        print(json.dumps({"status": "blocked", "reason": "missing local prerequisite",
                          "missing": missing}, sort_keys=True))
        return 2
    cases = (
        ("harness_import_prerequisite_and_defect_outcomes", load_outcomes),
        ("mixed_failure_and_missing_prerequisite", mixed_case_outcome),
        ("baseline_diagnostics_omit_linked_startup_log", baseline_linked_log_case),
        ("direct_basic_startup_timeout", lambda: direct_launch_case("basic")),
        ("direct_prebridge_marker", lambda: direct_launch_case("oversize")),
        ("ready_and_probe_markers_without_identity", lambda: direct_launch_case("marker_only")),
        ("in_host_profile_project_owner_before_edit_and_restart", fixture_handshake_case),
        ("native_primary_basic", lambda: native_case("basic")),
        ("native_primary_oversize", lambda: native_case("oversize")),
        ("native_primary_missing_startup_log", lambda: native_case("missing_startup")),
    )
    code, report = run_cases(cases, verbose=args.verbose)
    print(json.dumps(report, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
