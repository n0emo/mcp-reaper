#!/usr/bin/env python3
"""Offline provisioning regression tests for the private native worker path.

This test imports the real H-owned provision helper, uses the real production
installer, provisions a private copied bridge, and runs the real Lua
``analysis._worker_status`` against the installed manifest, receipt and companion
executable.  No REAPER process, network, publication or user profile is used.

Only the REAPER I/O boundary is fake in the Lua fixture.  The helper, installer,
manifest writer, receipt reader, executable digest/architecture checks and local
filesystem all run for real.

Exit codes: 0 all checks pass, 1 a regression failed, 2 missing local prerequisite.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/native-provisioning/worker_status.lua"
BRIDGE_SOURCE = ROOT / "bridge"
ANALYSIS_MODULE = BRIDGE_SOURCE / "mcp_reaper_analysis_worker.lua"
STORE_MODULE = BRIDGE_SOURCE / "mcp_reaper_runtime_store.lua"
DEFAULT_BINARY = ROOT / "target" / "release" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
find_lua = runpy.run_path(str(ROOT / "scripts/test-offline.py"))["find_lua"]


class Blocked(RuntimeError):
    def __init__(self, missing, extra=None):
        super().__init__("missing local prerequisite")
        self.missing = missing
        self.extra = extra or {}


class Failure(AssertionError):
    def __init__(self, message, extra=None):
        super().__init__(message)
        self.extra = extra or {}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def tree_files(root):
    root = Path(root)
    return {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in sorted(root.rglob("*")) if path.is_file()
    }


def require(condition, message):
    if not condition:
        raise Failure(message)


def blocked_payload(missing):
    return {
        "status": "blocked",
        "reason": "missing local prerequisite for native provisioning test",
        "missing": missing,
        "needed_api": sorted({item.get("needed_api") for item in missing if item.get("needed_api")}),
    }


def resolve_binary():
    override = os.environ.get("MCP_REAPER_STATIC_BINARY")
    binary = Path(override).expanduser() if override else DEFAULT_BINARY
    return binary.resolve()


def native_build_identity(installer, binary, binary_data, *, version, target):
    prerequisite = {"kind": "binary", "path": str(binary), "target": target,
                    "needed_api": "fresh build with embedded MCP_REAPER_BUILD_IDENTITY_V1"}
    if installer.BUILD_IDENTITY_MARKER not in binary_data:
        raise Blocked([{**prerequisite, "detail": "embedded build identity is absent"}])
    try:
        identity = installer.extract_build_identity(binary_data)
    except installer.Conflict as error:
        raise Failure(f"Selected binary has a malformed build identity: {error}") from error
    if identity["version"] != version or identity["target"] != target:
        raise Blocked([{**prerequisite,
                        "detail": "embedded build version or target does not match the bridge and host"}])
    return identity


def run_lua_fixture(lua, module_dir, resource_dir, worker_path, *arguments, extra_env=None):
    env = {
        **os.environ,
        "NATIVE_PROVISIONING_FAKE_OS": "macOS-arm64" if sys.platform == "darwin" else
                                       "Linux-x86_64" if os.name == "posix" else "Windows",
        # This must never be a provisioning shortcut.  A real manifest/receipt is
        # still required even when this legacy-looking variable points at a binary.
        "MCP_REAPER_ARTIFACT_WORKER": str(worker_path),
        **(extra_env or {}),
    }
    command = [lua, str(FIXTURE), str(BRIDGE_SOURCE), str(Path(module_dir).resolve(strict=True)),
               str(Path(resource_dir).resolve(strict=True)), *arguments]
    with tempfile.TemporaryDirectory(prefix="mcp-worker-inspect-") as directory:
        env["NATIVE_PROVISIONING_STATUS_DIR"] = directory
        completed = subprocess.run(
            command, cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=30, check=False,
        )
    if completed.returncode != 0:
        raise Failure(
            f"real Lua worker_status exited {completed.returncode}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}")
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    require(lines, f"real Lua worker_status produced no output: {completed.stderr!r}")
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError as error:
        raise Failure(f"real Lua worker_status output is not JSON: {lines[-1]!r}") from error


def run_lua_status(lua, module_dir, resource_dir, worker_path, *, fallback=False):
    arguments = ("fallback",) if fallback else ()
    return run_lua_fixture(lua, module_dir, resource_dir, worker_path, *arguments)


def check_status_available(status, module_dir, worker, manifest, target, version):
    require(status.get("available") is True, f"worker_status did not report available: {status}")
    require(Path(status.get("path", "")).resolve() == Path(worker).resolve(),
            f"worker_status path is not the provisioned companion: {status}")
    require(Path(status.get("manifest", "")).resolve() == Path(manifest).resolve(),
            f"worker_status manifest is not the installed manifest: {status}")
    require(status.get("target") == target, f"worker_status target mismatch: {status}")
    require(status.get("build") == version, f"worker_status build mismatch: {status}")
    require(int(status.get("protocol") or 0) == 1, f"worker_status protocol mismatch: {status}")
    require(Path(status.get("path", "")).resolve().is_relative_to(Path(module_dir).resolve()),
            f"worker_status path is outside the private copied source directory: {status}")


def check_status_unavailable(status, reason_fragment):
    require(status.get("available") is False, f"worker_status unexpectedly available: {status}")
    require(status.get("code") == "worker_unavailable",
            f"worker_status used an unexpected error code: {status}")
    require(status.get("message"), f"worker_status has no diagnostic: {status}")
    if reason_fragment:
        fragments = (reason_fragment,) if isinstance(reason_fragment, str) else reason_fragment
        require(any(fragment.lower() in status["message"].lower() for fragment in fragments),
                f"worker_status did not reject {reason_fragment}: {status}")


def make_private_dirs(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def verify_receipts(installer, provisioned, resource, target):
    module_dir = Path(provisioned["module_dir"])
    worker = Path(provisioned["worker"])
    manifest = Path(provisioned["manifest"])
    main_receipt_path = resource / ".mcp-reaper" / "install-receipt.json"
    worker_receipt_path = resource / ".mcp-reaper" / "artifact-worker-receipt.json"
    require(main_receipt_path.is_file(), "production installer did not write the install receipt")
    require(worker_receipt_path.is_file(), "production installer did not write the worker receipt")
    main_receipt = json.loads(main_receipt_path.read_text(encoding="utf-8"))
    worker_receipt = json.loads(worker_receipt_path.read_text(encoding="utf-8"))
    require(main_receipt["schema_version"] == 1, main_receipt)
    require(main_receipt["resource_identity"] == installer.resource_identity(resource), main_receipt)
    require(any(row["path"].startswith("Scripts/mcp-reaper/") for row in main_receipt["owned_files"]),
            "install receipt does not own the private copied bridge modules")
    require(worker_receipt["schema_version"] == 1, worker_receipt)
    require(worker_receipt["kind"] == "mcp-reaper-artifact-worker-receipt", worker_receipt)
    require(worker_receipt["manifest_path"] == "Scripts/mcp-reaper/artifact-worker.json",
            worker_receipt)
    require(worker_receipt["executable_path"] == installer._worker_binary_relative(target),
            worker_receipt)
    require(worker_receipt["manifest_sha256"] == sha256_file(manifest), worker_receipt)
    require(worker_receipt["executable_sha256"] == sha256_file(worker), worker_receipt)
    require(worker_receipt["target"] == target, worker_receipt)
    main_source = main_receipt.get("source") or {}
    require(main_source.get("manifest_sha256") == worker_receipt["manifest_sha256"], main_source)
    require(main_source.get("executable_sha256") == worker_receipt["executable_sha256"], main_source)
    require(main_source.get("build") == worker_receipt.get("build"), main_source)
    require(json.loads(manifest.read_text(encoding="utf-8")).get("bridge_manifest_sha256")
            == main_receipt["manifest_sha256"], "worker manifest does not prove the complete module receipt")
    status = installer.status(resource)
    require(status["installed"] is True, status)
    require(status["artifact_worker"] == worker_receipt, status)
    verified = installer._verify_worker_source(
        manifest, module_dir, expected_version=provisioned["version"], companion=worker)
    require(verified["binary_sha256"] == sha256_file(worker), verified)
    require(verified["manifest_sha256"] == sha256_file(manifest), verified)
    require(verified["target"] == target, verified)
    require(verified["owner"]["kind"] == "mcp-reaper-install", verified)
    return main_receipt_path, worker_receipt_path, worker_receipt


def verify_provision_evidence(provisioned, resource, installer, common, isolation, worker_receipt):
    make = getattr(isolation, "make_provision_evidence", None)
    if make is None:
        raise Blocked([{"kind": "api", "path": "scripts/test-runtime-isolation.py",
                        "needed_api": "make_provision_evidence"}])
    evidence = make(resource, provisioned)
    # This is the exact strict-JSON write used by the native caller.
    strict = json.dumps(evidence, allow_nan=False, sort_keys=True)
    scratch = Path(resource).parent / "evidence"
    reference = common.write_evidence(
        scratch, "isolation/fixture/provision.json", evidence,
        "Production provisioning evidence payload")
    written = json.loads((scratch / reference["path"]).read_text(encoding="utf-8"))
    require(written == evidence, "common.write_evidence did not round-trip provisioning evidence")
    require(json.dumps(written, allow_nan=False, sort_keys=True) == strict,
            "provisioning evidence changed after the strict JSON write")

    root = Path(resource).resolve()
    expected_paths = {
        "module_dir": "Scripts/mcp-reaper",
        "manifest": "Scripts/mcp-reaper/artifact-worker.json",
        "worker": installer._worker_binary_relative(provisioned["target"]),
        "receipt": ".mcp-reaper/artifact-worker-receipt.json",
    }
    for key, expected in expected_paths.items():
        value = evidence.get(key)
        require(value == expected, f"provisioning evidence {key} is not relative: {value!r}")
        require(not Path(value).is_absolute(), f"provisioning evidence {key} is absolute")
        path = (root / value).resolve()
        require(path.is_relative_to(root), f"provisioning evidence {key} escapes resource")
        require(path.is_dir() if key == "module_dir" else path.is_file(),
                f"provisioning evidence {key} file is missing: {path}")

    require(evidence.get("version") == provisioned["version"], evidence)
    require(evidence.get("target") == provisioned["target"], evidence)
    require(evidence.get("source_commit") == provisioned["source_commit"], evidence)
    require(evidence.get("install_id") == worker_receipt["install_id"], evidence)
    require(evidence.get("resource_identity") == installer.resource_identity(resource), evidence)
    require(evidence.get("resource_identity") == worker_receipt["resource_identity"], evidence)
    require(evidence.get("source_directory_relative") == expected_paths["module_dir"], evidence)
    installer_record = evidence.get("installer") or {}
    require(installer_record.get("manifest") == expected_paths["manifest"], installer_record)
    require(installer_record.get("executable") == expected_paths["worker"], installer_record)
    require(installer_record.get("manifest_sha256") == sha256_file(root / expected_paths["manifest"]),
            installer_record)
    require(installer_record.get("executable_sha256") == sha256_file(root / expected_paths["worker"]),
            installer_record)
    require(installer_record.get("manifest_sha256") == worker_receipt["manifest_sha256"], installer_record)
    require(installer_record.get("executable_sha256") == worker_receipt["executable_sha256"], installer_record)
    return evidence


def verify_private_copy(provisioned, resource):
    module_dir = Path(provisioned["module_dir"]).resolve()
    source = BRIDGE_SOURCE.resolve()
    require(module_dir.is_relative_to(resource.resolve()),
            f"private module directory is outside the disposable resource: {module_dir}")
    require(module_dir != source and not module_dir.is_relative_to(source)
            and not source.is_relative_to(module_dir),
            f"source directory was not privately copied: {module_dir}")
    source_files = tree_files(source)
    module_files = {name: digest for name, digest in tree_files(module_dir).items()
                    if name.endswith(".lua")}
    require(module_files, f"private module directory has no copied Lua files: {module_dir}")
    for name, digest in sorted(module_files.items()):
        require(name in source_files, f"private copy contains an unexpected module: {name}")
        require(source_files[name] == digest, f"private copy differs from its source: {name}")
    require("mcp_reaper_analysis_worker.lua" in module_files, "analysis worker module was not copied")
    require("mcp_reaper_bridge.lua" in module_files, "bridge entry module was not copied")
    return module_dir


def exercise_lua_and_mutation(lua, provisioned, resource, target):
    module_dir = Path(provisioned["module_dir"])
    worker = Path(provisioned["worker"])
    manifest = Path(provisioned["manifest"])
    version = provisioned["version"]
    normal = run_lua_status(lua, module_dir, resource, worker)
    check_status_available(normal, module_dir, worker, manifest, target, version)

    # An environment variable naming a worker is not a provisioning shortcut.
    backup = manifest.with_name("artifact-worker.json.test-backup")
    shutil.move(manifest, backup)
    try:
        shortcut = run_lua_status(lua, module_dir, resource, worker)
        check_status_unavailable(shortcut, "manifest")
    finally:
        shutil.move(backup, manifest)
    restored = run_lua_status(lua, module_dir, resource, worker)
    check_status_available(restored, module_dir, worker, manifest, target, version)

    # Wrong-digest mutation must be rejected by both the real Lua verifier and the
    # production installer verifier.
    original = worker.read_bytes()
    try:
        tampered = bytearray(original)
        if not tampered:
            raise Failure("provisioned companion is empty")
        tampered[len(tampered) // 2] ^= 0xFF
        worker.write_bytes(tampered)
        mutated = run_lua_status(lua, module_dir, resource, worker)
        check_status_unavailable(mutated, "digest")
        try:
            installer_verify = load_module(
                "native_provisioning_install_verify", ROOT / "scripts/install-bridge.py")
            installer_verify._verify_worker_source(
                manifest, module_dir, expected_version=version, companion=worker)
        except installer_verify.Conflict:
            pass
        else:
            raise Failure("production installer accepted the wrong-digest companion")
    finally:
        worker.write_bytes(original)
        try:
            worker.chmod(0o700)
        except OSError:
            pass
    restored = run_lua_status(lua, module_dir, resource, worker)
    check_status_available(restored, module_dir, worker, manifest, target, version)
    return normal


def run_windows_supervisor(common, command, observe, *, timeout=25.0):
    """Bound the launch and settle its entire Job Object before reading output."""
    deadline = time.monotonic() + timeout
    expired = False
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with common.run_process(command, label="Windows worker supervisor", grace_seconds=2.0,
                                stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr) as process:
            observation = observe(process, min(15.0, max(0.0, deadline - time.monotonic())))
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                expired = True
        require(process.disposition["cleanup"] == "confirmed", process.disposition)
        if expired:
            raise Failure("Windows production supervisor failed to settle within its deadline")
        for stream in (stdout, stderr):
            stream.seek(0)
        return observation, stdout.read(8192), stderr.read(8192)


def exercise_windows_supervisor_timeout(common, scratch):
    """A timed-out fixture supervisor cannot leave its stream-inheriting child alive."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    child_pid = scratch / "supervisor-child.pid"
    python = getattr(sys, "_base_executable", None) or sys.executable
    child = ("import os,sys,time; from pathlib import Path; "
             "Path(sys.argv[1]).write_text(str(os.getpid())); print('child running', flush=True); time.sleep(60)")
    leader = ("import subprocess,sys; "
              "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]).wait()")
    handle = None

    def observe(process, timeout):
        nonlocal handle
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and process.poll() is None:
            try:
                pid = int(child_pid.read_text())
            except (FileNotFoundError, ValueError):
                time.sleep(0.02)
                continue
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            break
        require(bool(handle), "fixture supervisor did not spawn a live child")
        require(kernel.WaitForSingleObject(handle, 0) == 258, "fixture child was not live at the deadline")

    start = time.monotonic()
    try:
        try:
            run_windows_supervisor(common, [python, "-c", leader, child, str(child_pid)], observe, timeout=3.0)
        except Failure as error:
            require("failed to settle within its deadline" in str(error), f"unexpected timeout failure: {error}")
        else:
            raise Failure("lingering fixture supervisor unexpectedly completed")
        require(time.monotonic() - start < 8, "timed-out fixture supervisor cleanup exceeded its bound")
        require(kernel.WaitForSingleObject(handle, 0) == 0, "supervisor descendant survived its job cleanup")
    finally:
        if handle:
            kernel.CloseHandle(handle)
    return {"timeout": "bounded", "descendant": "exited"}


def exercise_windows_supervisor_launch(lua, provisioned, resource, installer, common):
    """Run the production launcher and observe its owned child without REAPER."""
    if os.name != "nt":
        return None  # The POSIX verifier has its own native integration checks.
    module_dir, worker = (Path(provisioned[key]) for key in ("module_dir", "worker"))
    filesystem = installer._windows_filesystem()
    driver = load_module("native_provisioning_worker_driver", ROOT / "scripts/artifact_worker_driver.py")
    main_receipt = resource / installer.MAIN_RECEIPT
    with tempfile.TemporaryDirectory(prefix="mcp-worker-launch-") as directory:
        scratch = Path(directory).resolve()
        root = scratch / "spool"
        filesystem.mkdir_private(root)
        instances = root / "instances"
        filesystem.mkdir_private(instances)
        observations = {}
        for case in ("valid_install", "missing_main_receipt"):
            instance = uuid.uuid4().hex
            owner = {"instance_id": instance, "session_id": uuid.uuid4().hex,
                     "project_id": uuid.uuid4().hex, "job_id": f"{instance}-{uuid.uuid4().hex}"}
            instance_dir = instances / instance
            workers = instance_dir / "artifact-workers-v1"
            job = workers / owner["job_id"]
            for path in (instance_dir, workers, job):
                filesystem.mkdir_private(path)
            driver._write(instances / f"{instance}.json", {
                "instance_id": instance, "session_id": owner["session_id"],
                "spool_directory": str(instance_dir), "heartbeat_unix_ms": int(time.time() * 1000),
                "reaper_version": "offline-fixture", "bridge_version": provisioned["version"],
                "artifact_worker_protocol": 1, "process_id": str(os.getpid()), "process_start": "fixture",
            })
            driver._write(job / "request.json", {
                "protocol": 1, "event": "capture", "owner": owner, "mode": "artifact",
                "encoding": "interleaved_f64le", "frames": 64, "sample_rate_hz": 48000,
                "channels": 1, "bins": 8, "source": {"take_guid": driver.TAKE_GUID,
                                                    "origin": "take_accessor_seconds"},
                "start_seconds": 0.0, "revision": "provision-test",
            })
            published = run_lua_fixture(lua, module_dir, resource, worker, "supervisor", json.dumps(owner),
                                        extra_env={"NATIVE_PROVISIONING_SPOOL_ROOT": str(root),
                                                   "NATIVE_PROVISIONING_JOB_DIR": str(job)})
            require(Path(published.get("script", "")) == job / "worker.ps1", published)
            backup = main_receipt.with_suffix(".backup")
            if case == "missing_main_receipt":
                main_receipt.rename(backup)
            try:
                def observe(process, timeout):
                    ready = driver._wait_for(job / "ready.json", process, timeout)
                    if ready is not None:
                        driver._write(job / "cancel.json", {"protocol": 1, "event": "cancel", "owner": owner})
                    return ready

                ready, stdout, stderr = run_windows_supervisor(common, published["command"], observe)
                error = driver._read(job / "error.json")
                require((job / "worker.exit").is_file(), (stdout, stderr, error))
                exit_code = int((job / "worker.exit").read_text())
                if case == "valid_install":
                    require(ready and ready.get("owner") == owner, (ready, stdout, stderr, error))
                else:
                    require(ready is None and not (job / "worker.exec").exists(), (ready, error))
                    check_status_unavailable({"available": False, **(error or {})}, "receipt")
                    require(exit_code == 1, (exit_code, error))
                observations[case] = {"worker_ready": ready is not None,
                                      "worker_exit": exit_code}
            finally:
                if backup.exists():
                    backup.rename(main_receipt)
        return observations


def _write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def exercise_binding_mutations(lua, provisioned, resource, installer, target, version):
    """Exercise W receipt/owner/path binding against the actual provisioned pair."""
    module_dir = Path(provisioned["module_dir"])
    worker = Path(provisioned["worker"])
    manifest = Path(provisioned["manifest"])
    main_receipt = resource / ".mcp-reaper" / "install-receipt.json"
    worker_receipt_path = resource / ".mcp-reaper" / "artifact-worker-receipt.json"
    originals = {
        "main": main_receipt.read_bytes(),
        "worker_receipt": worker_receipt_path.read_bytes(),
        "manifest": manifest.read_bytes(),
    }
    archive = resource.parent / "detached-archive"
    archive_bridge = archive / "bridge"
    shutil.copytree(BRIDGE_SOURCE, archive_bridge)
    archive_manifest = archive / "artifact-worker.json"
    archive_worker = archive / ("mcp-reaper-worker.exe" if "windows" in target else "mcp-reaper-worker")
    findings = []

    def restore():
        main_receipt.write_bytes(originals["main"])
        worker_receipt_path.write_bytes(originals["worker_receipt"])
        manifest.write_bytes(originals["manifest"])
        archive_manifest.unlink(missing_ok=True)
        archive_worker.unlink(missing_ok=True)

    def status():
        return run_lua_status(lua, module_dir, resource, worker)

    def expect_rejected(label, fragment):
        result = status()
        if result.get("available") is not False:
            findings.append({"case": label, "result": result})
        else:
            check_status_unavailable(result, fragment)
        return result

    try:
        # The installed pair is accepted only while both the worker receipt and the
        # authoritative main install receipt bind the same installation.
        check_status_available(status(), module_dir, worker, manifest, target, version)

        for label, receipt_path in (("main", main_receipt), ("worker", worker_receipt_path)):
            backup = receipt_path.with_suffix(".backup")
            receipt_path.rename(backup)
            try:
                expect_rejected(f"missing-{label}-receipt", "receipt")
            finally:
                backup.rename(receipt_path)

        main = _read_json(main_receipt)
        main["resource_identity"] = "0" * 64
        _write_json(main_receipt, main)
        expect_rejected("main-resource-identity", "main installation receipt")
        main_receipt.write_bytes(originals["main"])

        main = _read_json(main_receipt)
        main["owned_files"][0]["path"] = "../escape.lua"
        _write_json(main_receipt, main)
        expect_rejected("main-owned-path", ("main installation receipt", "main receipt"))
        main_receipt.write_bytes(originals["main"])

        main = _read_json(main_receipt)
        main["owned_files"][0]["sha256"] = "0" * 64
        _write_json(main_receipt, main)
        expect_rejected("main-owned-hash", ("main installation receipt", "main receipt"))
        main_receipt.write_bytes(originals["main"])

        main = _read_json(main_receipt)
        main["manifest_sha256"] = "0" * 64
        _write_json(main_receipt, main)
        expect_rejected("main-manifest-hash", ("main installation receipt", "complete bridge manifest"))
        main_receipt.write_bytes(originals["main"])

        # Worker receipt and manifest can agree with each other while claiming a
        # different install ID; the unchanged authoritative main receipt must reject it.
        manifest_data = _read_json(manifest)
        manifest_data["owner"]["install_id"] = "foreign-worker-install"
        _write_json(manifest, manifest_data)
        worker_receipt = _read_json(worker_receipt_path)
        worker_receipt["install_id"] = "foreign-worker-install"
        worker_receipt["owner"]["install_id"] = "foreign-worker-install"
        worker_receipt["manifest_sha256"] = sha256_file(manifest)
        _write_json(worker_receipt_path, worker_receipt)
        expect_rejected("self-consistent-worker-install-id", "main installation receipt")
        restore()

        # A package-archive owner is only legal beside the bridge archive parent,
        # never at the installed module manifest location.
        manifest_data = _read_json(manifest)
        manifest_data["owner"] = {"kind": "package-archive", "name": "fixture"}
        _write_json(manifest, manifest_data)
        expect_rejected("package-archive-installed-location", ("package-archive", "manifest owner"))
        restore()

        # A detached archive location cannot claim ownership of the installation.
        installed_manifest = _read_json(manifest)
        installed_manifest["path"] = archive_worker.name
        installed_manifest.pop("bridge_manifest_sha256", None)
        shutil.copy2(worker, archive_worker)
        _write_json(archive_manifest, installed_manifest)
        check_status_unavailable(
            run_lua_status(lua, archive_bridge, resource, archive_worker),
            ("installed-worker manifest", "archive worker manifest"))

        # A legitimate package-archive pair beside the bridge parent remains valid.
        archive_worker.chmod(0o700)
        archive_record = _read_json(manifest)
        archive_record["path"] = archive_worker.name
        archive_record["bytes"] = archive_worker.stat().st_size
        archive_record["sha256"] = sha256_file(archive_worker)
        archive_record["owner"] = {"kind": "package-archive", "name": "mcp-reaper"}
        archive_record.pop("bridge_manifest_sha256", None)
        _write_json(archive_manifest, archive_record)
        legit = run_lua_status(lua, archive_bridge, resource, archive_worker)
        require(legit.get("available") is True,
                f"legitimate archive package pair was rejected: {legit}")
        require(Path(legit.get("path", "")).resolve() == archive_worker.resolve(),
                f"legitimate archive pair resolved the wrong worker: {legit}")
    finally:
        restore()

    if findings:
        raise Failure(f"receipt/owner binding gaps accepted by real Lua worker_status: {findings}")
    return {
        "main_receipt": str(main_receipt),
        "worker_receipt": str(worker_receipt_path),
        "legit_archive": str(archive_manifest),
        "findings": findings,
    }


def exercise_symlink_receipts(installer, provisioned, resource):
    main_receipt, worker_receipt, worker_receipt_record = provisioned["receipts"]
    module_dir = Path(provisioned["module_dir"])
    worker = Path(provisioned["worker"])
    outside = resource.parent / "outside-receipts"
    outside.mkdir(mode=0o700)

    # Main install receipt symlink must not be followed by the production installer.
    main_target = outside / "install-receipt.json"
    original_main = main_receipt.read_bytes()
    original_main_mode = stat.S_IMODE(main_receipt.stat().st_mode)
    main_target.write_bytes(original_main)
    main_backup = main_receipt.with_suffix(".backup")
    main_receipt.rename(main_backup)
    os.symlink(main_target, main_receipt)
    try:
        try:
            installer.status(resource)
        except installer.Conflict as error:
            require("symbolic link" in str(error).lower(), f"unexpected conflict: {error}")
        else:
            raise Failure("production installer followed a symlinked install receipt")
    finally:
        main_receipt.unlink()
        main_backup.rename(main_receipt)
    require(main_receipt.read_bytes() == original_main, "main receipt restore changed bytes")
    require(stat.S_IMODE(main_receipt.stat().st_mode) == original_main_mode,
            "main receipt restore changed mode")

    # Worker receipt symlink must be refused before any owned file is removed.
    worker_target = outside / "artifact-worker-receipt.json"
    original_worker_receipt = worker_receipt.read_bytes()
    original_worker_mode = stat.S_IMODE(worker_receipt.stat().st_mode)
    worker_target.write_bytes(original_worker_receipt)
    worker_backup = worker_receipt.with_suffix(".backup")
    worker_receipt.rename(worker_backup)
    os.symlink(worker_target, worker_receipt)
    try:
        try:
            installer.uninstall(resource)
        except installer.Conflict as error:
            require("symbolic link" in str(error).lower(), f"unexpected conflict: {error}")
        else:
            raise Failure("production installer followed a symlinked worker receipt")
        require(worker_receipt.is_symlink(), "refused worker receipt symlink was replaced")
        require(worker_target.read_bytes() == original_worker_receipt,
                "refused worker receipt changed its symlink target")
        require(worker.is_file(), "refused uninstall removed the provisioned companion")
        require((module_dir / "mcp_reaper_bridge.lua").is_file(),
                "refused uninstall removed the private bridge")
    finally:
        worker_receipt.unlink()
        worker_backup.rename(worker_receipt)
    require(worker_receipt.read_bytes() == original_worker_receipt,
            "worker receipt restore changed bytes")
    require(stat.S_IMODE(worker_receipt.stat().st_mode) == original_worker_mode,
            "worker receipt restore changed mode")
    status = installer.status(resource)
    require(status["artifact_worker"] == worker_receipt_record, status)
    return {"main": str(main_receipt), "worker": str(worker_receipt)}


def exercise_schema_fixtures(common, scratch):
    """Exercise the real tool-output validator and coverage append path.

    Schemas are injected only into the existing loader; the validator itself is the
    production ``common._validate_tool_schema`` path. The original loader is restored
    in ``finally``.
    """
    class Input:
        def write(self, value): pass
        def flush(self): pass

    class Process:
        def __init__(self, structured):
            response = {
                "jsonrpc": "2.0", "id": 1,
                "result": {"structuredContent": structured, "content": []},
            }
            self.stdout = iter([json.dumps(response) + "\n"])
            self.stdin = Input()

    def call(name, structured, schema, coverage):
        with mock.patch.dict(os.environ, {"MCP_REAPER_COVERAGE_FILE": str(coverage)}, clear=False), \
                mock.patch.object(common, "_load_tool_output_schemas",
                                  lambda: {name: schema}):
            mcp = common.Mcp(Process(structured))
            try:
                result = mcp.tool_result(name, {})
            except common.McpProtocolError as error:
                return "rejected", str(error)
            return "accepted", result

    cases = (
        ("if-then-violated",
         {"kind": "a"},
         {"type": "object", "if": {"properties": {"kind": {"const": "a"}},
                                  "required": ["kind"]},
          "then": {"required": ["must_for_a"]}, "else": {"required": ["must_for_else"]}}),
        ("not-forbidden",
         {"forbidden": True},
         {"type": "object", "not": {"required": ["forbidden"]}}),
        ("unique-items-scalar",
         [1, 1],
         {"type": "array", "uniqueItems": True, "items": {"type": "integer"}}),
        ("unique-items-key-order",
         [{"a": 1, "b": 2}, {"b": 2, "a": 1}],
         {"type": "array", "uniqueItems": True, "items": {"type": "object"}}),
        ("max-properties-zero",
         {"x": 1},
         {"type": "object", "maxProperties": 0}),
        ("sibling-with-oneof",
         {"a": 1},
         {"type": "object", "required": ["sibling"],
          "oneOf": [{"required": ["a"]}, {"required": ["b"]}]}),
        ("sibling-with-anyof",
         {"a": 1},
         {"type": "object", "required": ["sibling"],
          "anyOf": [{"required": ["a"]}, {"required": ["b"]}]}),
        ("sibling-with-ref",
         {"a": 1},
         {"type": "object", "required": ["sibling"],
          "$defs": {"branch": {"required": ["a"]}}, "$ref": "#/$defs/branch"}),
        ("false-schema",
         {"anything": True},
         False),
        ("false-const-vs-int-zero",
         0,
         {"type": "integer", "const": False}),
    )
    results = []
    failures = []
    for name, structured, schema in cases:
        coverage = scratch / f"coverage-{name}.jsonl"
        outcome, diagnostic = call(name, structured, schema, coverage)
        if outcome != "rejected":
            failures.append({"case": name, "outcome": outcome})
        if coverage.exists() and coverage.stat().st_size:
            failures.append({"case": name, "coverage": coverage.read_text(encoding="utf-8")})
        results.append({"case": name, "outcome": outcome,
                        "diagnostic": diagnostic[:240] if isinstance(diagnostic, str) else "ok"})

    positive = (
        ("positive-basic",
         {"job_id": "a" * 32 + "-" + "b" * 32},
         {"type": "object", "required": ["job_id"],
          "properties": {"job_id": {"type": "string",
                                    "pattern": "^[0-9a-f]{32}-[0-9a-f]{32}$"}}}),
        ("positive-conditional",
         {"kind": "a", "must_for_a": 1},
         {"type": "object", "if": {"properties": {"kind": {"const": "a"}},
                                  "required": ["kind"]},
          "then": {"required": ["must_for_a"]}, "else": {"required": ["must_for_else"]}}),
    )
    for name, structured, schema in positive:
        coverage = scratch / f"coverage-{name}.jsonl"
        outcome, diagnostic = call(name, structured, schema, coverage)
        if outcome != "accepted":
            failures.append({"case": name, "outcome": outcome, "diagnostic": diagnostic})
        elif not coverage.is_file():
            failures.append({"case": name, "coverage": "missing"})
        else:
            lines = [line for line in coverage.read_text(encoding="utf-8").splitlines() if line]
            if lines != [json.dumps({"tool": name})]:
                failures.append({"case": name, "coverage": lines})
        results.append({"case": name, "outcome": outcome,
                        "diagnostic": diagnostic[:240] if isinstance(diagnostic, str)
                        else "ok"})

    if failures:
        raise Failure(f"tool-output keyword/coverage gaps: {failures}")
    return {"cases": len(results), "results": results}


def exercise_legacy_tool_contracts(common, scratch):
    """Validate the four restored legacy descriptors through the real loader.

    This deliberately does not inject a schema: the checked-in 151-tool
    inventory must contain these four names and the production loader must return
    their real output schemas to ``Mcp.tool_result``.
    """
    schemas = common._load_tool_output_schemas()
    require(len(schemas) == 151,
            f"checked-in tool output inventory is {len(schemas)} tools, expected 151")
    require(len(set(schemas)) == len(schemas),
            "checked-in tool output inventory contains duplicate names")
    names = ("get_project_name", "inspect_tracks", "create_midi_item", "create_midi_notes")
    missing = [name for name in names if name not in schemas]
    require(not missing, f"checked-in 151-tool inventory is missing legacy descriptors: {missing}")

    class Input:
        def write(self, value): pass
        def flush(self): pass

    class Process:
        def __init__(self, structured):
            response = {
                "jsonrpc": "2.0", "id": 1,
                "result": {"structuredContent": structured, "content": []},
            }
            self.stdout = iter([json.dumps(response) + "\n"])
            self.stdin = Input()

    def call(name, structured, coverage):
        with mock.patch.dict(os.environ, {"MCP_REAPER_COVERAGE_FILE": str(coverage)}, clear=False):
            mcp = common.Mcp(Process(structured))
            try:
                return "accepted", mcp.tool_result(name, {})
            except common.McpProtocolError as error:
                return "rejected", str(error)

    track_guid = "{AABBCCDD-EEFF-0011-2233-445566778899}"
    item_guid = "{00112233-4455-6677-8899-AABBCCDDEEFF}"
    positive = {
        "get_project_name": {"name": "Private Fixture Project"},
        "inspect_tracks": {"tracks": [
            {"index": 1, "name": "Track 1", "track_guid": track_guid}]},
        "create_midi_item": {"item_guid": item_guid, "length_seconds": 4.0,
                             "start_seconds": 0.0, "track_guid": track_guid},
        "create_midi_notes": {"inserted_count": 1, "item_guid": item_guid},
    }
    malformed = {
        "get_project_name": (
            ("missing-name", {}),
            ("wrong-name-type", {"name": 7}),
        ),
        "inspect_tracks": (
            ("missing-tracks", {}),
            ("zero-based-index", {"tracks": [
                {"index": 0, "name": "Track 1", "track_guid": track_guid}]}),
            ("malformed-guid", {"tracks": [
                {"index": 1, "name": "Track 1", "track_guid": "not-a-guid"}]}),
        ),
        "create_midi_item": (
            ("missing-item-guid", {"length_seconds": 4.0, "start_seconds": 0.0,
                                   "track_guid": track_guid}),
            ("zero-length", {"item_guid": item_guid, "length_seconds": 0,
                             "start_seconds": 0.0, "track_guid": track_guid}),
            ("malformed-guid", {"item_guid": "not-a-guid", "length_seconds": 4.0,
                                "start_seconds": 0.0, "track_guid": track_guid}),
        ),
        "create_midi_notes": (
            ("missing-count", {"item_guid": item_guid}),
            ("zero-count", {"inserted_count": 0, "item_guid": item_guid}),
            ("malformed-guid", {"inserted_count": 1, "item_guid": "not-a-guid"}),
        ),
    }

    results = []
    failures = []
    for name in names:
        coverage = scratch / f"legacy-positive-{name}.jsonl"
        outcome, diagnostic = call(name, positive[name], coverage)
        if outcome != "accepted":
            failures.append({"case": f"{name}:positive", "outcome": outcome,
                             "diagnostic": diagnostic})
        else:
            lines = [line for line in coverage.read_text(encoding="utf-8").splitlines() if line] \
                if coverage.is_file() else []
            if lines != [json.dumps({"tool": name})]:
                failures.append({"case": f"{name}:positive", "coverage": lines})
        results.append({"case": f"{name}:positive", "outcome": outcome})

        for label, structured in malformed[name]:
            coverage = scratch / f"legacy-negative-{name}-{label}.jsonl"
            outcome, diagnostic = call(name, structured, coverage)
            if outcome != "rejected":
                failures.append({"case": f"{name}:{label}", "outcome": outcome})
            if coverage.exists() and coverage.stat().st_size:
                failures.append({"case": f"{name}:{label}",
                                 "coverage": coverage.read_text(encoding="utf-8")})
            results.append({"case": f"{name}:{label}", "outcome": outcome,
                            "diagnostic": diagnostic[:240] if isinstance(diagnostic, str) else ""})

    if failures:
        raise Failure(f"legacy tool contract/coverage gaps: {failures}")
    return {"tool_count": len(schemas), "cases": len(results), "results": results}


def exercise_mcp_wrapper(common, scratch):
    """Use the actual Mcp wrapper with fake JSON-RPC frames, not a name list."""
    coverage = scratch / "coverage.jsonl"
    success = {
        "jsonrpc": "2.0", "id": 1,
        "result": {"structuredContent": {"job_id": "a" * 32 + "-" + "b" * 32},
                   "content": []},
    }
    error = {
        "jsonrpc": "2.0", "id": 2,
        "result": {"isError": True, "content": [{"type": "text", "text": "worker_unavailable"}]},
    }

    class Input:
        def __init__(self):
            self.messages = []

        def write(self, value):
            self.messages.append(value)

        def flush(self):
            pass

    class Process:
        def __init__(self, lines=None):
            self.stdout = iter(lines or [
                json.dumps(success) + "\n",
                json.dumps(error) + "\n",
            ])
            self.stdin = Input()

    with mock.patch.dict(os.environ, {"MCP_REAPER_COVERAGE_FILE": str(coverage)}, clear=False):
        mcp = common.Mcp(Process())
        success_result = mcp.tool_result("start_artifact_export", {"request_id": "success"})
        error_result = mcp.tool_result("start_artifact_export", {"request_id": "error"})
    require(success_result["structuredContent"] == {"job_id": "a" * 32 + "-" + "b" * 32},
            success_result)
    require(not success_result.get("isError"), success_result)
    require(error_result.get("isError") is True, error_result)
    lines = [line for line in coverage.read_text(encoding="utf-8").splitlines() if line]
    require(len(lines) == 1, f"success/error coverage logging mismatch: {lines}")
    logged = json.loads(lines[0])
    require(logged == {"tool": "start_artifact_export"},
            f"Mcp wrapper logged something other than the successful tool call: {logged}")
    require(not isinstance(logged, list), "Mcp wrapper logged a list of names")
    require("worker_unavailable" in error_result["content"][0]["text"], error_result)

    malformed_diagnostics = []
    for label, structured in (
            ("malformed-success-jobid", {"job_id": "fixture-job"}),
            ("missing-success-jobid", {})):
        path = scratch / f"coverage-{label}.jsonl"
        response = {
            "jsonrpc": "2.0", "id": 1,
            "result": {"structuredContent": structured, "content": []},
        }
        with mock.patch.dict(os.environ, {"MCP_REAPER_COVERAGE_FILE": str(path)}, clear=False):
            malformed = common.Mcp(Process([json.dumps(response) + "\n"]))
            try:
                malformed.tool_result("start_artifact_export", {"request_id": label})
            except common.McpProtocolError as error:
                require("contract" in str(error).lower() or "job_id" in str(error).lower(),
                        f"{label} raised an unclear protocol error: {error}")
                malformed_diagnostics.append({"case": label, "error": str(error)})
            else:
                raise Failure(f"{label} earned success coverage without a valid job_id")
        require(not path.exists() or path.stat().st_size == 0,
                f"{label} earned a coverage line despite malformed output")
    return {"success": success_result, "error": error_result, "coverage": str(coverage),
            "malformed_success": malformed_diagnostics}


def _git_environment(scratch):
    home = scratch / "git-home"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_AUTHOR_NAME": "mcp-reaper offline test",
        "GIT_AUTHOR_EMAIL": "offline@example.invalid",
        "GIT_COMMITTER_NAME": "mcp-reaper offline test",
        "GIT_COMMITTER_EMAIL": "offline@example.invalid",
    }


def _run_git(root, args, environment):
    completed = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True,
        env=environment, check=False)
    require(completed.returncode == 0,
            f"git {' '.join(args)} failed: {completed.stderr.decode('utf-8', 'replace')}")
    return completed.stdout


_FIXTURE_EXCLUDED_TREES = (
    ".git", "target", "dist", "native-evidence", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv", "venv",
    "htmlcov",
)


def _fixture_excluded(relative):
    if any(relative == name or relative.startswith(name + "/")
           for name in _FIXTURE_EXCLUDED_TREES):
        return True
    if relative.endswith((".pyc", ".pyo")) or relative == ".coverage":
        return True
    if relative == ".DS_Store" or relative.endswith("/.DS_Store"):
        return True
    return any(part in {"__pycache__", "node_modules"} for part in relative.split("/"))


def _explicit_git_source_paths(scratch):
    """Read the exact current source set with Git, independently of the digest helper.

    Generated/evidence trees that the normative digest excludes are filtered by
    this test fixture, then cross-checked against the production path helper.
    """
    environment = _git_environment(scratch)
    raw = _run_git(ROOT, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                   environment)
    paths = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        relative = item.decode("utf-8")
        if not _fixture_excluded(relative):
            paths.append(relative)
    deleted = _run_git(ROOT, ["ls-files", "-z", "--deleted"], environment).split(b"\0")
    deleted = [item.decode("utf-8") for item in deleted if item]
    require(not deleted,
            f"private source copy cannot represent tracked deletions without Git index metadata: {deleted}")
    require(len(paths) == len(set(paths)), "Git source inventory contains duplicate paths")
    return set(paths)


def _copy_private_git_source(scratch, label, provenance):
    """Copy exactly the Git-visible source set into a private, offline Git tree."""
    source_paths = _explicit_git_source_paths(scratch)
    require(provenance.source_paths(ROOT) == source_paths,
            "production source path helper disagrees with the explicit Git inventory")
    root = scratch / label
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    for relative in sorted(source_paths):
        source = ROOT / relative
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        require(source.is_file() and not source.is_symlink(),
                f"private source copy only supports regular files: {relative}")
        shutil.copy2(source, destination)
    environment = _git_environment(scratch)
    _run_git(root, ["init", "-q"], environment)
    _run_git(root, ["config", "core.autocrlf", "false"], environment)
    _run_git(root, ["config", "core.safecrlf", "false"], environment)
    _run_git(root, ["add", "-A"], environment)
    copied = provenance.source_paths(root)
    require(copied == source_paths,
            f"private Git source copy changed the canonical path set: "
            f"missing={sorted(source_paths - copied)} extra={sorted(copied - source_paths)}")
    return root


def exercise_source_proof_units(installer, scratch, binary, target, version, embedded):
    """Exercise concrete source-manifest/source-root bypasses without a fresh binary."""
    provenance = installer.source_provenance
    root = scratch / "source-proof"
    bridge = root / "bridge"
    bridge.mkdir(mode=0o700, parents=True)
    for path in sorted(BRIDGE_SOURCE.glob("*.lua")):
        shutil.copy2(path, bridge / path.name)
    (root / "target" / "evilbridge").mkdir(parents=True)
    (root / "wrong").mkdir()
    shutil.copy2(bridge / "mcp_reaper_bridge.lua",
                 root / "target" / "evilbridge" / "mcp_reaper_bridge.lua")
    shutil.copy2(bridge / "mcp_reaper_bridge.lua",
                 root / "wrong" / "mcp_reaper_bridge.lua")
    (root / ".gitignore").write_text("*.ignored.lua\n", encoding="utf-8")
    ignored = bridge / "mcp_reaper_forged.ignored.lua"
    ignored.write_text("return { forged = true }\n", encoding="utf-8")
    environment = _git_environment(scratch)
    _run_git(root, ["init", "-q"], environment)
    _run_git(root, ["config", "core.autocrlf", "false"], environment)
    _run_git(root, ["add", "-A"], environment)

    canonical = provenance.source_paths(root)
    ignored_relative = f"bridge/{ignored.name}"
    require(ignored_relative not in canonical,
            "ignored bridge Lua unexpectedly entered the canonical source set")
    snapshot = installer._snapshot_bridge_lua(bridge)
    require(ignored.name in snapshot,
            "bridge snapshot omitted an ignored .lua file; bypass assertion is not meaningful")

    findings = []
    ignored_resource = make_private_dirs(scratch / "ignored-bridge-resource")
    try:
        installer.provision_private_worker(
            ignored_resource, bridge, binary, target=target, version=version,
            source_commit_value=embedded["source"].get("base_commit"), source_root=root)
    except installer.Conflict as error:
        require("canonical source set" in str(error) or "not part" in str(error),
                f"ignored bridge Lua was rejected for an unrelated reason: {error}")
        for relative in ("install-receipt.json", "artifact-worker-receipt.json"):
            require(not (ignored_resource / ".mcp-reaper" / relative).exists(),
                    f"ignored bridge Lua rejection left a trusted receipt: {relative}")
    else:
        findings.append("ignored Git-excluded bridge Lua was provisioned under the canonical digest")

    # Mutate a canonical bridge file but keep the manifest's claimed source at the
    # binary's embedded identity A. The actual file digests are B.
    with (bridge / "mcp_reaper_analysis_worker.lua").open("ab") as handle:
        handle.write(b"\n-- forged source manifest payload\n")
    files = []
    for name in sorted(snapshot):
        path = bridge / name
        files.append({"path": name, "sha256": sha256_file(path),
                      "bytes": path.stat().st_size, "mode": path.stat().st_mode & 0o777})
    manifest = scratch / "forged-source-manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1,
        "kind": "mcp-reaper-verified-source-map",
        "source": embedded["source"],
        "files": files,
    }, sort_keys=True), encoding="utf-8")

    if hasattr(installer, "_verify_source_map"):
        try:
            installer._verify_source_map(manifest, bridge, embedded["source"])
        except installer.Conflict:
            pass
        else:
            findings.append("forged source manifest was accepted by _verify_source_map")
    else:
        # The unsupported manifest alternative may be removed entirely.
        pass

    parameters = inspect.signature(installer.provision_private_worker).parameters
    if "source_manifest" in parameters:
        resource = make_private_dirs(scratch / "forged-manifest-resource")
        try:
            installer.provision_private_worker(
                resource, bridge, binary, target=target, version=version,
                source_commit_value=embedded["source"].get("base_commit"),
                source_manifest=manifest)
        except installer.Conflict:
            for relative in ("install-receipt.json", "artifact-worker-receipt.json"):
                require(not (resource / ".mcp-reaper" / relative).exists(),
                        f"forged source manifest rejection left a trusted receipt: {relative}")
        except TypeError as error:
            if "source_manifest" not in str(error):
                raise
        else:
            findings.append("actual provision accepted a forged source manifest")

    accepted_root = installer._source_root_for_bridge(bridge, source_root=root)
    require(Path(accepted_root).resolve() == root.resolve(),
            f"exact <source_root>/bridge was not accepted: {accepted_root!r}")
    for label, candidate in (
            ("excluded-target-child", root / "target" / "evilbridge"),
            ("wrong-subdir", root / "wrong")):
        try:
            installer._source_root_for_bridge(candidate, source_root=root)
        except installer.Conflict:
            pass
        else:
            findings.append(f"{label} bridge was accepted outside the canonical root/bridge")
        child_resource = make_private_dirs(scratch / f"{label}-resource")
        try:
            installer.provision_private_worker(
                child_resource, candidate, binary, target=target, version=version,
                source_commit_value=embedded["source"].get("base_commit"), source_root=root)
        except installer.Conflict:
            for relative in ("install-receipt.json", "artifact-worker-receipt.json"):
                require(not (child_resource / ".mcp-reaper" / relative).exists(),
                        f"{label} rejection left a trusted receipt: {relative}")
        else:
            findings.append(f"actual provision accepted {label} outside root/bridge")

    if findings:
        raise Failure(f"source proof bypasses remain: {findings}")
    return {
        "forged_source_manifest": "rejected",
        "source_root_children": "rejected",
        "ignored_bridge_lua": "excluded-from-canonical-set",
    }


def exercise_mutated_source_tree(installer, binary, target, version, embedded, scratch):
    """Prove a private source copy matches the binary before mutating one bridge Lua."""
    provenance = installer.source_provenance
    source_before = tree_files(BRIDGE_SOURCE)
    root = _copy_private_git_source(scratch, "mutation-source", provenance)
    baseline = provenance.canonical_source_digest(root)
    require(baseline == embedded["source"]["sha256"],
            "private source copy does not reproduce the selected binary's canonical source digest; "
            "mutation rejection would be unrelated to the mutation")
    require(provenance.canonical_source_digest(ROOT) == baseline,
            "private source copy differs from the live source tree canonical digest")

    baseline_resource = make_private_dirs(scratch / "mutation-baseline-resource")
    baseline_result = installer.provision_private_worker(
        baseline_resource, root / "bridge", binary, target=target, version=version,
        source_commit_value=embedded["source"].get("base_commit"), source_root=root)
    require(baseline_result.get("ok") is True,
            f"unmodified private source copy was not provisionable: {baseline_result!r}")
    receipt = baseline_resource / ".mcp-reaper" / "install-receipt.json"
    require(receipt.is_file(),
            "baseline private source provisioning did not create a trusted receipt")

    victim = root / "bridge" / "mcp_reaper_analysis_worker.lua"
    original = victim.read_bytes()
    original_mode = victim.stat().st_mode & 0o777
    try:
        victim.write_bytes(original + b"\n-- mutated private source tree\n")
        require((victim.stat().st_mode & 0o777) == original_mode,
                "mutating the private bridge Lua changed its mode")
        mutated = provenance.canonical_source_digest(root)
        require(mutated != baseline,
                "mutating the private bridge Lua did not change the canonical source digest")

        forged_resource = make_private_dirs(scratch / "mutation-forged-resource")
        try:
            installer.provision_private_worker(
                forged_resource, root / "bridge", binary, target=target, version=version,
                source_commit_value=embedded["source"].get("base_commit"), source_root=root)
        except installer.Conflict as error:
            rejection = str(error)
            require("source" in rejection.lower() or "identity" in rejection.lower(),
                    f"mutated source was rejected for an unrelated reason: {rejection}")
        else:
            raise Failure("actual provision accepted a private source tree with one mutated bridge Lua")
        for relative in ("install-receipt.json", "artifact-worker-receipt.json",
                         "install-transaction.json"):
            require(not (forged_resource / ".mcp-reaper" / relative).exists(),
                    f"mutated source rejection left a partial trusted receipt: {relative}")
        module = forged_resource / "Scripts" / "mcp-reaper"
        require(not module.exists() or not any(module.rglob("*.lua")),
                "mutated source rejection left a partial bridge installation")
    finally:
        victim.write_bytes(original)
        os.chmod(victim, original_mode)
    require(provenance.canonical_source_digest(root) == baseline,
            "restoring the private bridge Lua did not restore the baseline source digest")
    require(tree_files(BRIDGE_SOURCE) == source_before,
            "source proof mutated the real bridge source tree")
    return {
        "baseline_matches_binary": True,
        "baseline_receipt": str(receipt),
        "mutated_digest": mutated,
        "rejection": rejection,
        "partial_receipt": False,
    }


def exercise_cli_same_version_invalidation(lua, provisioned, resource, installer, scratch):
    """Reproduce the review with the real executable already proven against its source root."""
    bridge_version = provisioned["version"]
    worker = Path(provisioned["worker"])
    module_dir = Path(provisioned["module_dir"])
    prior = installer.status(resource)
    current_binary = sha256_file(worker)
    plain = scratch / "same-version-payload"
    shutil.copytree(BRIDGE_SOURCE, plain)

    def cli(action, *extra, code=0):
        run = subprocess.run(
            [sys.executable, str(ROOT / "scripts/install-bridge.py"), action,
             "--resource-dir", str(resource), "--payload", str(plain),
             "--version", bridge_version, *extra],
            capture_output=True, text=True, timeout=30,
        )
        require(run.returncode == code, f"same-version {action}: {run.stdout}\n{run.stderr}")
        return json.loads(run.stdout)

    unchanged = cli("install", "--require-companion")
    require(unchanged["companion"]["state"] == "existing_verified", unchanged)
    require(sha256_file(worker) == current_binary, "unchanged install replaced the real worker")
    check_status_available(
        run_lua_status(lua, module_dir, resource, worker), module_dir, worker,
        provisioned["manifest"], provisioned["target"], bridge_version)

    module = plain / "mcp_reaper_json.lua"
    with module.open("ab") as handle:
        handle.write(b"\n-- same-version upgrade regression\n")
    before_upgrade = tree_files(resource)
    cli("upgrade", "--require-companion", code=2)
    require(tree_files(resource) == before_upgrade, "blocked upgrade changed the provisioned installation")
    upgrade = cli("upgrade")
    require(upgrade["companion"]["state"] == "retired_stale", upgrade)
    after = installer.status(resource)
    require(after["receipt"]["manifest_sha256"] != prior["receipt"]["manifest_sha256"], after)
    require("source" not in after["receipt"] and after["artifact_worker"] is None, after)
    require(not worker.exists() and not Path(provisioned["manifest"]).exists(),
            "previous real executable or manifest survived retirement")
    check = run_lua_status(lua, module_dir, resource, worker, fallback=True)
    check_status_unavailable(check, None)
    require(check.get("legacy_fallback") is True, check)
    return {"unchanged": "existing_verified", "changed": "retired_stale", "legacy_fallback": True}


def exercise_compiled_archive_pair(lua, installer, binary, target, version, scratch):
    """Run the public archive install against the actual compiled bridge proof."""
    archive = scratch / "compiled-archive"
    payload = archive / "bridge"
    shutil.copytree(BRIDGE_SOURCE, payload)
    copied_binary = archive / (
        "mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    shutil.copy2(binary, copied_binary)
    expected = installer._load_payload(payload, version=version)[2]
    require(installer.embedded_bridge_manifest(copied_binary.read_bytes()) == expected,
            "compiled executable does not authenticate the complete shipped bridge manifest")
    packaging = load_module("native_provisioning_packaging", ROOT / "scripts/package-bridge.py")
    packaging.write_worker_manifest(archive / "artifact-worker.json", copied_binary,
                                    target=target, version=version)
    resource = make_private_dirs(scratch / "compiled-archive-resource")
    run = subprocess.run(
        [sys.executable, str(ROOT / "scripts/install-bridge.py"), "install",
         "--resource-dir", str(resource), "--payload", str(payload),
         "--companion", "--require-companion"],
        capture_output=True, text=True, timeout=30,
    )
    require(run.returncode == 0, f"compiled archive install: {run.stdout}\n{run.stderr}")
    verified = installer.validate_worker_against_main(resource)
    installed = verified["worker"]
    worker = resource / installed["executable_path"]
    module_dir = resource / "Scripts/mcp-reaper"
    manifest = resource / installed["manifest_path"]
    require(sha256_file(worker) == sha256_file(binary), "archive install changed compiled worker bytes")
    check_status_available(
        run_lua_status(lua, module_dir, resource, worker), module_dir, worker, manifest, target, version)
    return {"bridge_manifest_sha256": expected, "executable_sha256": installed["executable_sha256"]}


def run():
    missing = []
    if not FIXTURE.is_file():
        missing.append({"kind": "fixture", "path": str(FIXTURE), "needed_api": "worker_status.lua"})
    for path in (ANALYSIS_MODULE, STORE_MODULE):
        if not path.is_file():
            missing.append({"kind": "bridge", "path": str(path), "needed_api": path.name})
    if missing:
        raise Blocked(missing)

    runtime = load_module("native_provisioning_runtime", ROOT / "scripts/test-runtime.py")
    common = runtime.common
    installer = runtime._module(ROOT / "scripts/install-bridge.py",
                                "native_provisioning_installer")
    isolation = load_module("native_provisioning_isolation",
                            ROOT / "scripts/test-runtime-isolation.py")
    provision = getattr(runtime, "provision_private_bridge", None)
    if provision is None:
        missing.append({"kind": "api", "path": "scripts/test-runtime.py",
                        "needed_api": "provision_private_bridge"})
    if not hasattr(isolation, "make_provision_evidence"):
        missing.append({"kind": "api", "path": "scripts/test-runtime-isolation.py",
                        "needed_api": "make_provision_evidence"})
    for name in ("install", "status", "uninstall", "_verify_worker_source", "Conflict",
                 "_binary_architecture", "_target_platform", "resource_identity",
                 "extract_build_identity", "_verified_worker_from_binary"):
        if not hasattr(installer, name):
            missing.append({"kind": "api", "path": "scripts/install-bridge.py",
                            "needed_api": name})
    lua, _ = find_lua()
    if not lua:
        missing.append({"kind": "runtime", "name": "lua", "needed_api": "real Lua worker_status"})
    binary = resolve_binary()
    if not binary.is_file():
        missing.append({"kind": "binary", "path": str(binary), "needed_api": "built companion"})
    target = common.host_target()
    if target is None:
        missing.append({"kind": "architecture", "name": platform_machine(), "needed_api": "matching host target"})
    if missing:
        raise Blocked(missing)

    if target != installer._host_target():
        raise Blocked([{"kind": "architecture", "target": target,
                        "installer_target": installer._host_target(),
                        "needed_api": "matching production installer target"}])
    binary_data = binary.read_bytes()
    store_text = STORE_MODULE.read_text(encoding="utf-8")
    version_match = re.search(r'bridge_version\s*=\s*"([^"]+)"', store_text)
    if not version_match:
        raise Blocked([{"kind": "bridge", "path": str(STORE_MODULE),
                        "needed_api": "bridge_version"}])
    bridge_version = version_match.group(1)
    embedded = native_build_identity(installer, binary, binary_data, version=bridge_version, target=target)
    if installer._binary_architecture(binary_data) != installer._target_platform(target):
        raise Blocked([{"kind": "architecture", "path": str(binary), "target": target,
                         "needed_api": "release binary matching host target"}])
    if b"artifact-worker" not in binary_data:
        raise Blocked([{"kind": "binary", "path": str(binary),
                         "needed_api": "artifact-worker-capable release binary"}])
    embedded_source = embedded["source"]["base_commit"]
    try:
        installer._verified_worker_from_binary(
            binary, target=target, version=bridge_version,
            source_commit_value="0" * 40)
    except installer.Conflict:
        pass
    else:
        raise Failure("actual companion accepted a claimed source that differs from its embedded identity")

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-native-provisioning-") as temporary:
        scratch = Path(temporary)
        extra = {}
        timeout_result = exercise_windows_supervisor_timeout(common, scratch)
        extra["windows_supervisor_timeout"] = timeout_result
        wrapper_result = exercise_mcp_wrapper(common, scratch)
        schema_result = exercise_schema_fixtures(common, scratch)
        legacy_result = exercise_legacy_tool_contracts(common, scratch)
        extra.update({"mcp_wrapper": wrapper_result, "schema_fixtures": schema_result,
                      "legacy_tools": legacy_result})
        try:
            source_proof = exercise_source_proof_units(
                installer, scratch, binary, target, bridge_version, embedded)
        except Failure as error:
            error.extra.update(extra)
            raise
        extra["source_proof"] = source_proof
        root_digest = installer.source_provenance.canonical_source_digest(ROOT)
        if root_digest != embedded["source"]["sha256"]:
            extra["mutation_source"] = {
                "status": "gated",
                "reason": "private source copy cannot match the stale selected binary; "
                          "no mutation rejection is claimed until a fresh binary exists",
            }
            raise Blocked([{
                "kind": "binary",
                "path": str(binary),
                "needed_api": "fresh build whose embedded source identity matches the current source tree",
                "detail": json.dumps({
                    "embedded_source_sha256": embedded["source"]["sha256"],
                    "computed_source_sha256": root_digest,
                    "base_commit": embedded["source"].get("base_commit"),
                    "dirty": embedded["source"].get("dirty"),
                }, sort_keys=True),
            }], extra=extra)
        resource = make_private_dirs(scratch / "resource")
        source_before = tree_files(BRIDGE_SOURCE)
        provisioned = provision(resource, binary=binary, source_commit=embedded_source)
        source_after = tree_files(BRIDGE_SOURCE)
        require(source_before == source_after, "provision helper modified the source bridge directory")
        require(provisioned.get("source_commit") == embedded_source,
                f"provision helper source_commit does not match the binary identity: {provisioned!r}")
        require(provisioned.get("version") == bridge_version,
                f"provision helper version does not match the bridge: {provisioned!r}")
        module_dir = verify_private_copy(provisioned, resource)
        worker = Path(provisioned["worker"])
        manifest = Path(provisioned["manifest"])
        require(worker.is_file(), f"provision helper did not install the companion: {worker}")
        require(manifest.is_file(), f"provision helper did not install the manifest: {manifest}")
        require(provisioned.get("ok") is True,
                f"provision helper returned an invalid result: {provisioned!r}")
        require(provisioned.get("action") == "provision-worker",
                f"provision helper did not use the actual provision-worker helper: {provisioned!r}")
        require(provisioned.get("source_directory_relative") == "Scripts/mcp-reaper",
                f"provision helper source directory is not the installed module path: {provisioned!r}")
        require((provisioned.get("companion") or {}).get("state") == "installed",
                f"provision helper did not report an installed companion: {provisioned!r}")
        require(Path(provisioned.get("source_directory", "")).resolve() == module_dir,
                f"provision helper source_directory is not the private module directory: {provisioned!r}")
        require(Path(provisioned.get("receipt", "")).is_file(),
                f"provision helper did not return the worker receipt: {provisioned!r}")
        main_receipt, worker_receipt, worker_record = verify_receipts(
            installer, provisioned, resource, target)
        provisioned["receipts"] = (main_receipt, worker_receipt, worker_record)
        provision_evidence = verify_provision_evidence(
            provisioned, resource, installer, common, isolation, worker_record)

        normal_status = exercise_lua_and_mutation(lua, provisioned, resource, target)
        supervisor_launch = exercise_windows_supervisor_launch(lua, provisioned, resource, installer, common)
        binding_status = exercise_binding_mutations(
            lua, provisioned, resource, installer, target, provisioned["version"])
        symlink_result = exercise_symlink_receipts(installer, provisioned, resource)
        mutation_result = exercise_mutated_source_tree(
            installer, binary, target, provisioned["version"], embedded, scratch)
        upgrade_resource = make_private_dirs(scratch / "same-version-resource")
        upgrade_fixture = provision(upgrade_resource, binary=binary, source_commit=embedded_source)
        same_version = exercise_cli_same_version_invalidation(
            lua, upgrade_fixture, upgrade_resource, installer, scratch)
        archive_pair = exercise_compiled_archive_pair(
            lua, installer, binary, target, provisioned["version"], scratch)

        return {
            "status": "passed",
            "resource": str(resource),
            "module_dir": str(module_dir),
            "source_dir_is_private": True,
            "worker": str(worker),
            "manifest": str(manifest),
            "target": target,
            "version": provisioned["version"],
            "normal_status": normal_status,
            "windows_supervisor_launch": supervisor_launch,
            "windows_supervisor_timeout": timeout_result,
            "binding_status": binding_status,
            "provision_evidence": provision_evidence,
            "symlink_receipts": symlink_result,
            "mcp_wrapper": wrapper_result,
            "schema_fixtures": schema_result,
            "legacy_tools": legacy_result,
            "source_proof": source_proof,
            "mutation_source": mutation_result,
            "same_version_upgrade": same_version,
            "compiled_archive_pair": archive_pair,
        }


def platform_machine():
    import platform
    return platform.machine()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true",
                        help="Accepted for the repository's offline self-test convention.")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = run()
    except Blocked as error:
        payload = blocked_payload(error.missing)
        payload.update(error.extra)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 2
    except Failure as error:
        payload = {"status": "failed", "reason": str(error)}
        payload.update(error.extra)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        if args.verbose:
            traceback.print_exc()
        return 1
    except Exception as error:
        print(json.dumps({"status": "failed", "reason": f"{type(error).__name__}: {error}",
                          "traceback": traceback.format_exc()[-4000:]},
                         ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
