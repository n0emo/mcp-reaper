#!/usr/bin/env python3
"""Offline build-provenance conformance tests.

The default binary is the parent-built release executable at
``target/release/mcp-reaper``. It may be overridden with
``MCP_REAPER_BUILD_PROVENANCE_BINARY`` for a trusted parent-built artifact.
No fixture binary is ever executed. The optional build-info probe executes only
that trusted binary and never starts MCP or a REAPER application.

Exit codes:
    0  provenance, canonical source and bridge digests, static parser, and provisioning pass
    1  one or more contract assertions failed
    2  missing prerequisite/API, or an honest BLOCKED stale-binary result
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BINARY = ROOT / "target" / "release" / (
    "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
MARKER = b"MCP_REAPER_BUILD_IDENTITY_V1\n"
BRIDGE_MANIFEST_MARKER = b"MCP_REAPER_BRIDGE_MANIFEST_V1\n"
MAX_IDENTITY_JSON = 16 * 1024
SOURCE_DOMAIN = b"MCP_REAPER_SOURCE_TREE_V2\0"
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
EXCLUDED_TREES = {
    ".git",
    "target",
    "dist",
    "native-evidence",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "htmlcov",
}


class AssertionFailure(AssertionError):
    pass


class MissingPrerequisite(RuntimeError):
    pass


class Blocked(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise AssertionFailure(message)


def sha256_bytes(value):
    return hashlib.sha256(value).hexdigest()


def package_version(root=ROOT):
    text = (Path(root) / "Cargo.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    if not match:
        raise MissingPrerequisite("Cargo.toml has no package version")
    return match.group(1)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git_run(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=30,
    )
    return result.returncode, result.stdout


def git_top_level(root=ROOT):
    root = Path(root).resolve()
    code, stdout = git_run(root, "rev-parse", "--show-toplevel")
    if code != 0:
        return None
    try:
        top = Path(stdout.decode("utf-8").strip()).resolve()
    except UnicodeDecodeError:
        return None
    return top if top == root else None


def git_head(root=ROOT):
    code, stdout = git_run(root, "rev-parse", "--verify", "HEAD")
    if code != 0:
        return None
    try:
        value = stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return value if COMMIT_RE.fullmatch(value) else None


def git_dirty(root=ROOT):
    code, stdout = git_run(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if code != 0:
        return True
    return bool(stdout)


def excluded(path):
    path = path[2:] if path.startswith("./") else path
    if any(path == name or path.startswith(name + "/") for name in EXCLUDED_TREES):
        return True
    if path.endswith(".pyc") or path.endswith(".pyo") or path == ".coverage":
        return True
    if path == ".DS_Store" or path.endswith("/.DS_Store"):
        return True
    return any(part in {"__pycache__", "node_modules"} for part in path.split("/"))


def git_source_paths(root, top):
    code, stdout = git_run(
        root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
    )
    if code != 0:
        return None
    paths = set()
    for raw in stdout.split(b"\0"):
        if not raw:
            continue
        try:
            path = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise AssertionFailure(f"git reported a non-UTF-8 source path: {error}") from error
        if "\\" in path:
            raise AssertionFailure(f"source path has a backslash: {path!r}")
        if not excluded(path):
            paths.add(path)
    return paths


def walk_source_paths(root=ROOT):
    root = Path(root)
    paths = set()

    def walk(directory):
        for entry in os.scandir(directory):
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            if excluded(relative):
                continue
            if entry.is_dir(follow_symlinks=False):
                walk(path)
            elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                paths.add(relative)
            else:
                raise AssertionFailure(f"source path is a special file: {relative}")

    walk(root)
    return paths


def source_paths(root=ROOT):
    root = Path(root).resolve()
    top = git_top_level(root)
    if top is not None:
        paths = git_source_paths(root, top)
        if paths is not None:
            return paths
    return walk_source_paths(root)


def u64(value):
    return struct.pack("<Q", value)


def u32(value):
    return struct.pack("<I", value)


def mode_of(path, follow_symlinks=False):
    if os.name != "posix":
        return 0
    return os.stat(path, follow_symlinks=follow_symlinks).st_mode & 0o777


def canonical_v2_digest(root=ROOT):
    root = Path(root).resolve()
    canonical_root = root
    digest = hashlib.sha256()
    digest.update(SOURCE_DOMAIN)
    for relative in sorted(source_paths(root)):
        path = root / relative
        digest.update(u64(len(relative.encode("utf-8"))))
        digest.update(relative.encode("utf-8"))
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            digest.update(b"D")
            continue
        if stat.S_ISLNK(metadata.st_mode):
            target = os.readlink(path)
            resolved = Path(target) if os.path.isabs(target) else path.parent / target
            canonical = resolved.resolve(strict=True)
            try:
                canonical.relative_to(canonical_root)
            except ValueError as error:
                raise AssertionFailure(f"source symlink escapes the repository: {relative}") from error
            if not canonical.is_file():
                raise AssertionFailure(f"source symlink must target a regular file: {relative}")
            target_relative = canonical.relative_to(canonical_root).as_posix()
            data = canonical.read_bytes()
            digest.update(b"L")
            digest.update(u64(len(target_relative.encode("utf-8"))))
            digest.update(target_relative.encode("utf-8"))
            digest.update(u32(mode_of(canonical)))
            digest.update(u64(len(data)))
            digest.update(data)
        elif stat.S_ISREG(metadata.st_mode):
            data = path.read_bytes()
            digest.update(b"F")
            digest.update(u32(mode_of(path)))
            digest.update(u64(len(data)))
            digest.update(data)
        else:
            raise AssertionFailure(f"source path is not a regular file: {relative}")
    return digest.hexdigest()


def _local_git(root, *args):
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        env=env,
        timeout=120,
    )


def _prepare_git_source_copy(destination):
    destination = Path(destination)
    expected = sorted(source_paths(ROOT))
    missing = []
    for relative in expected:
        source = ROOT / relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            metadata = os.lstat(source)
        except FileNotFoundError:
            missing.append(relative)
            continue
        if stat.S_ISLNK(metadata.st_mode):
            os.symlink(os.readlink(source), target)
        elif stat.S_ISREG(metadata.st_mode):
            try:
                os.link(source, target)
            except OSError:
                # The repository and temp root may be on different filesystems.
                # A byte-for-byte copy preserves the exact source identity.
                shutil.copy2(source, target)
        else:
            raise AssertionFailure(f"source path is not a regular file: {relative}")

    init = _local_git(destination, "init", "--quiet")
    require(init.returncode == 0,
            f"test-owned Git index initialization failed: {init.stderr.decode('utf-8', 'replace')}")
    added = _local_git(destination, "add", "-f", "-A", "--", ".")
    require(added.returncode == 0,
            f"test-owned Git index add failed: {added.stderr.decode('utf-8', 'replace')}")

    # Preserve tracked-deletion records without creating a real commit: an
    # index entry whose worktree file is absent is hashed as "D" by V2.
    for relative in missing:
        placeholder = destination / relative
        placeholder.parent.mkdir(parents=True, exist_ok=True)
        placeholder.write_bytes(b"")
        staged = _local_git(destination, "add", "-f", "--", relative)
        placeholder.unlink()
        require(staged.returncode == 0,
                f"test-owned Git index could not preserve deleted path {relative!r}: "
                f"{staged.stderr.decode('utf-8', 'replace')}")

    listed = _local_git(destination, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    require(listed.returncode == 0,
            f"test-owned Git index listing failed: {listed.stderr.decode('utf-8', 'replace')}")
    actual = sorted(raw.decode("utf-8") for raw in listed.stdout.split(b"\0") if raw)
    require(actual == expected,
            "test-owned Git source copy does not preserve the exact source path set")
    return destination


def _mutate_bridge_copy(root):
    candidates = sorted(
        path for path in source_paths(root)
        if path.startswith("bridge/") and path.endswith(".lua")
    )
    require(candidates, "source tree has no bridge Lua file to mutate")
    relative = candidates[0]
    path = Path(root) / relative
    data = path.read_bytes()
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    path.unlink()
    path.write_bytes(data + b"-- provenance mutation fixture\n")
    os.chmod(path, mode)
    return relative


def run_production_source_helper(identity, binary, install_bridge, digest_matches):
    helper = load_module(
        "source_provenance_production", ROOT / "scripts" / "source_provenance.py"
    )
    production = helper.canonical_source_digest(ROOT)
    independent = canonical_v2_digest(ROOT)
    require(production == independent,
            "production canonical source helper disagrees with the independent V2 oracle")
    require(production == identity["source"]["sha256"] or not digest_matches,
            "production canonical source helper disagrees with the trusted binary")

    root = Path(tempfile.mkdtemp(prefix="mcp-reaper-source-proof-"))
    resource = Path(tempfile.mkdtemp(prefix="mcp-reaper-source-proof-resource-"))
    try:
        _prepare_git_source_copy(root)
        unmutated_production = helper.canonical_source_digest(root)
        unmutated_independent = canonical_v2_digest(root)
        require(unmutated_production == independent,
                "production helper changed the canonical digest of the exact private source copy")
        require(unmutated_independent == independent,
                "independent oracle changed the canonical digest of the exact private source copy")
        if digest_matches:
            require(unmutated_production == identity["source"]["sha256"],
                    "private source-copy baseline does not equal the trusted binary source identity")

        mutated = _mutate_bridge_copy(root)
        mutated_production = helper.canonical_source_digest(root)
        mutated_independent = canonical_v2_digest(root)
        require(mutated_production == mutated_independent,
                "production helper and independent oracle disagree on the mutated source tree")
        require(mutated_production != unmutated_production,
                f"mutating {mutated} did not change the canonical source digest")

        if digest_matches:
            if identity["source"]["base_commit"] is None:
                raise Blocked("mutated source provisioning requires a non-null base commit")
            expect_conflict(lambda: install_bridge.provision_private_worker(
                resource, root / "bridge", binary,
                target=identity["target"], version=identity["version"],
                source_commit_value=identity["source"]["base_commit"],
                expected_source_sha256=identity["source"]["sha256"],
                source_root=root,
            ), "mutated bridge source provisioning")
        return digest_matches
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(resource, ignore_errors=True)


def extract_static(data):
    positions = []
    start = 0
    while True:
        found = data.find(MARKER, start)
        if found < 0:
            break
        positions.append(found)
        start = found + len(MARKER)
    if not positions:
        raise MissingPrerequisite("trusted binary has no embedded build identity")
    if len(positions) != 1:
        raise AssertionFailure(f"trusted binary has {len(positions)} identity markers")
    payload_start = positions[0] + len(MARKER)
    payload_end = data.find(b"\n", payload_start)
    if payload_end < 0:
        raise AssertionFailure("embedded build identity is unterminated")
    payload = data[payload_start:payload_end]
    if len(payload) > MAX_IDENTITY_JSON:
        raise AssertionFailure("embedded build identity exceeds 16 KiB")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AssertionFailure(f"embedded identity is not UTF-8: {error}") from error
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise AssertionFailure(f"embedded identity is not JSON: {error}") from error
    return value, payload


def extract_static_bridge_manifest(data):
    count = data.count(BRIDGE_MANIFEST_MARKER)
    require(count == 1, f"trusted binary has {count} bridge manifest markers")
    start = data.index(BRIDGE_MANIFEST_MARKER) + len(BRIDGE_MANIFEST_MARKER)
    framed = data[start:start + 65]
    require(re.fullmatch(rb"[a-f0-9]{64}\n", framed),
            "embedded bridge manifest must be 64 lowercase hex bytes followed by LF")
    return framed[:-1].decode("ascii")


def canonical_bridge_manifest(version, root=ROOT):
    paths = source_paths(root)
    directory = Path(root) / "bridge"
    require(stat.S_ISDIR(directory.lstat().st_mode), "bridge must be a real directory")
    records = []
    for path in sorted(directory.iterdir(), key=lambda path: path.name):
        if not path.name.endswith(".lua"):
            continue
        require(stat.S_ISREG(path.lstat().st_mode), f"{path} is not a regular file")
        require(f"bridge/{path.name}" in paths, f"{path} is absent from canonical source paths")
        records.append({
            "destination": f"Scripts/mcp-reaper/{path.name}",
            "kind": "bridge_entry" if path.name == "mcp_reaper_bridge.lua" else "bridge_module",
            "sha256": sha256_bytes(path.read_bytes()),
        })
    require(sum(record["kind"] == "bridge_entry" for record in records) == 1,
            "canonical bridge sources must contain exactly one entry")
    canonical = json.dumps({
        "files": records,
        "name": "mcp-reaper",
        "schema_version": 1,
        "version": version,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return records, sha256_bytes(canonical)


def validate_identity(identity, expected_version):
    require(isinstance(identity, dict), "identity is not an object")
    require(set(identity) == {"schema_version", "version", "target", "source"},
            f"identity fields are {sorted(identity)}")
    require(identity["schema_version"] == 1, "schema_version is not 1")
    require(isinstance(identity["version"], str)
            and VERSION_RE.fullmatch(identity["version"]),
            "identity version is invalid")
    require(identity["version"] == expected_version,
            f"identity version {identity['version']!r} != Cargo version {expected_version!r}")
    require(isinstance(identity["target"], str) and identity["target"],
            "identity target is invalid")
    source = identity["source"]
    require(isinstance(source, dict), "identity source is not an object")
    require(set(source) == {"kind", "sha256", "base_commit", "dirty"},
            f"source fields are {sorted(source)}")
    require(source["kind"] == "git-worktree-sha256-v2",
            f"source.kind is {source['kind']!r}")
    require(isinstance(source["sha256"], str) and SHA256_RE.fullmatch(source["sha256"]),
            "source.sha256 is invalid")
    require(source["base_commit"] is None
            or (isinstance(source["base_commit"], str)
                and COMMIT_RE.fullmatch(source["base_commit"])),
            "source.base_commit is neither null nor 40 lowercase hex")
    require(isinstance(source["dirty"], bool), "source.dirty is not boolean")


def run_build_info(binary, flag):
    result = subprocess.run(
        [str(binary), flag],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise MissingPrerequisite(
            f"trusted binary does not provide {flag}: "
            f"exit {result.returncode}: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout


def marker_payload(identity):
    return json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")


def d_extract(install_bridge, data, *, version, target):
    return install_bridge.extract_build_identity(
        data, expected_version=version, expected_target=target)


def expect_conflict(operation, label):
    try:
        operation()
    except Exception as error:
        name = type(error).__name__
        if name == "Conflict":
            return
        raise AssertionFailure(f"{label} raised {name}, not Conflict: {error}") from error
    raise AssertionFailure(f"{label} unexpectedly accepted")


def run_d_contract_tests(install_bridge, identity):
    version = identity["version"]
    target = identity["target"]
    compact = marker_payload(identity)
    framed = MARKER + compact + b"\n"
    require(d_extract(install_bridge, framed, version=version, target=target) == identity,
            "D parser does not accept the actual identity")

    nullable = json.loads(json.dumps(identity))
    nullable["source"]["base_commit"] = None
    nullable_payload = marker_payload(nullable)
    require(d_extract(install_bridge, MARKER + nullable_payload + b"\n",
                      version=version, target=target) == nullable,
            "D parser rejects nullable base_commit")

    padded = compact + b" " * (MAX_IDENTITY_JSON - len(compact))
    require(len(padded) == MAX_IDENTITY_JSON, "internal max-size fixture")
    require(d_extract(install_bridge, MARKER + padded + b"\n",
                      version=version, target=target)["source"] == identity["source"],
            "D parser rejects an identity at the 16 KiB limit")

    oversized = compact + b" " * (MAX_IDENTITY_JSON - len(compact) + 1)
    expect_conflict(lambda: d_extract(install_bridge, MARKER + oversized + b"\n",
                                      version=version, target=target),
                    "oversized identity")
    expect_conflict(lambda: d_extract(install_bridge, MARKER + compact,
                                      version=version, target=target),
                    "truncated identity")
    expect_conflict(lambda: d_extract(install_bridge, MARKER + b"{bad}\n",
                                      version=version, target=target),
                    "malformed identity")
    expect_conflict(lambda: d_extract(install_bridge, MARKER + compact + b"\n" + MARKER + compact + b"\n",
                                      version=version, target=target),
                    "duplicate identity marker")
    conflicting = json.loads(json.dumps(identity))
    conflicting["source"]["sha256"] = "0" * 64
    expect_conflict(lambda: d_extract(
        install_bridge,
        MARKER + compact + b"\n" + MARKER + marker_payload(conflicting) + b"\n",
        version=version, target=target,
    ), "conflicting identity markers")
    expect_conflict(lambda: d_extract(install_bridge, b"old binary without identity\n",
                                      version=version, target=target),
                    "old binary without identity")


def run_provisioning(install_bridge, binary, binary_data, identity):
    if identity["source"]["base_commit"] is None:
        raise Blocked("provision helper requires a 40-hex source commit; identity has null")
    target = identity["target"]
    host = install_bridge._host_target()
    if host is None or target != host:
        raise Blocked(f"trusted binary target {target!r} does not match test host {host!r}")
    root = Path(tempfile.mkdtemp(prefix="mcp-reaper-build-provenance-"))
    try:
        resource = root / "resource"
        resource.mkdir(mode=0o700)
        result = install_bridge.provision_private_worker(
            resource,
            ROOT / "bridge",
            binary,
            target=target,
            version=identity["version"],
            source_commit_value=identity["source"]["base_commit"],
            expected_source_sha256=identity["source"]["sha256"],
        )
        require(result.get("ok") is True, "provision helper did not report ok")
        manifest_path = Path(result["manifest"])
        receipt_path = Path(result["receipt"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        binary_sha = sha256_bytes(binary_data)
        require(manifest.get("build", {}).get("source") == identity["source"],
                "provisioned manifest source identity differs from the binary")
        require(manifest.get("build", {}).get("source_commit") == identity["source"]["base_commit"],
                "provisioned manifest source_commit differs from the binary")
        require(manifest.get("sha256") == binary_sha,
                "provisioned manifest binary sha256 differs from actual bytes")
        require(manifest.get("bytes") == len(binary_data),
                "provisioned manifest binary size differs from actual bytes")
        require(receipt.get("build", {}).get("source") == identity["source"],
                "worker receipt source identity differs from the binary")
        require(receipt.get("build", {}).get("source_commit") == identity["source"]["base_commit"],
                "worker receipt source_commit differs from the binary")
        require(receipt.get("executable_sha256") == binary_sha,
                "worker receipt executable sha256 differs from actual bytes")
        install_bridge.validate_worker_against_main(resource)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_manifest_mismatch(package_bridge, install_bridge, binary_data, identity):
    if identity["source"]["base_commit"] is None:
        raise Blocked("manifest mismatch fixture requires a 40-hex source commit")
    root = Path(tempfile.mkdtemp(prefix="mcp-reaper-manifest-provenance-"))
    try:
        executable = root / "mcp-reaper"
        executable.write_bytes(binary_data)
        os.chmod(executable, 0o755)
        manifest_path = root / "artifact-worker.json"
        manifest = package_bridge.write_worker_manifest(
            manifest_path,
            executable,
            target=identity["target"],
            version=identity["version"],
            source_commit_value=identity["source"]["base_commit"],
        )
        require(manifest["build"]["source"] == identity["source"],
                "actual manifest writer did not copy the embedded identity")
        manifest["build"]["source"]["sha256"] = "0" * 64
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        expect_conflict(lambda: install_bridge._verify_worker_source(
            manifest_path,
            root,
            expected_version=identity["version"],
            expected_owner="package-archive",
        ), "manifest source identity mismatch")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    binary = Path(os.environ.get(
        "MCP_REAPER_BUILD_PROVENANCE_BINARY", str(DEFAULT_BINARY)
    )).expanduser()
    if not binary.is_file() or binary.is_symlink():
        print(f"BLOCKED\tprerequisite\tmissing trusted binary: {binary}", flush=True)
        print("SUMMARY\tbuild-provenance\t0 passed\t0 failed\t1 blocked", flush=True)
        return 2
    passed = []

    def mark(name):
        passed.append(name)
        print(f"PASS\t{name}", flush=True)

    try:
        binary_data = binary.read_bytes()
        expected_version = package_version()
        identity, static_payload = extract_static(binary_data)
        validate_identity(identity, expected_version)
        mark("static-identity")

        # The optional CLI must return the same identity without entering MCP.
        for flag in ("build-info", "--build-info"):
            output = run_build_info(binary, flag)
            require(output == static_payload + b"\n",
                    f"{flag} output differs from the statically embedded JSON")
            require(json.loads(output) == identity,
                    f"{flag} parsed identity differs from the static identity")
        mark("build-info-cli")

        package_bridge = load_module("package_bridge_provenance", ROOT / "scripts" / "package-bridge.py")
        install_bridge = load_module("install_bridge_provenance", ROOT / "scripts" / "install-bridge.py")
        actual_platform = install_bridge._binary_architecture(binary_data)
        require(actual_platform == install_bridge._target_platform(identity["target"]),
                f"binary architecture {actual_platform} does not match identity target {identity['target']}")

        source = identity["source"]
        top = git_top_level()
        head = git_head() if top is not None else None
        dirty = git_dirty() if top is not None else True
        require(source["dirty"] == dirty,
                f"embedded dirty={source['dirty']} does not match Git worktree dirty={dirty}")
        if top is not None:
            require(source["base_commit"] == head,
                    f"embedded base_commit={source['base_commit']!r} does not match HEAD={head!r}")
        else:
            require(source["base_commit"] is None,
                    "non-Git source must not claim a base commit")
        mark("git-identity-truth")

        canonical = canonical_v2_digest()
        digest_matches = source["sha256"] == canonical
        mutation_checked = run_production_source_helper(
            identity, binary, install_bridge, digest_matches)
        mark("production-source-helper")
        if mutation_checked:
            mark("mutated-bridge-provision-rejected")
        require(d_extract(install_bridge, binary_data,
                          version=identity["version"], target=identity["target"]) == identity,
                "D static parser extraction differs from the actual embedded identity")
        mark("d-static-identity")

        run_d_contract_tests(install_bridge, identity)
        mark("d-bounded-parser-contract")

        if digest_matches or BRIDGE_MANIFEST_MARKER in binary_data:
            bridge_digest = extract_static_bridge_manifest(binary_data)
            require(install_bridge.embedded_bridge_manifest(binary_data) == bridge_digest,
                    "installer static extraction differs from the binary bridge manifest")
            mark("static-bridge-manifest")

            records, expected_bridge = canonical_bridge_manifest(expected_version)
            receipt_records = [
                {"path": record["destination"], "kind": record["kind"], "sha256": record["sha256"]}
                for record in reversed(records)
            ]
            require(install_bridge.manifest_digest(expected_version, records) == expected_bridge
                    and install_bridge.manifest_digest(expected_version, receipt_records) == expected_bridge,
                    "installer bridge manifest disagrees with the independent canonical digest")
            if digest_matches:
                require(bridge_digest == expected_bridge,
                        f"embedded bridge manifest {bridge_digest} != canonical {expected_bridge}")
            if bridge_digest == expected_bridge:
                mark("bridge-manifest-source-binding")

        if digest_matches:
            run_provisioning(install_bridge, binary, binary_data, identity)
            mark("provision-source-binding")
        run_manifest_mismatch(package_bridge, install_bridge, binary_data, identity)
        mark("manifest-mismatch-rejected")

        if not digest_matches:
            print(
                "BLOCKED\tcanonical-source\tembedded digest "
                f"{source['sha256']} does not match current canonical V2 {canonical}; "
                "fresh parent build after source freeze required",
                flush=True,
            )
            print(f"SUMMARY\tbuild-provenance\t{len(passed)} passed\t0 failed\t1 blocked", flush=True)
            return 2
        mark("canonical-source")
        print(
            "SUMMARY\tbuild-provenance\t"
            f"{len(passed)} passed\t0 failed\t0 blocked",
            flush=True,
        )
        print(
            "identity\t"
            f"version={identity['version']} target={identity['target']} "
            f"source={canonical} dirty={str(source['dirty']).lower()}",
            flush=True,
        )
        return 0
    except MissingPrerequisite as error:
        print(f"BLOCKED\tprerequisite\t{error}", flush=True)
        print(f"SUMMARY\tbuild-provenance\t{len(passed)} passed\t0 failed\t1 blocked", flush=True)
        return 2
    except Blocked as error:
        print(f"BLOCKED\tprerequisite\t{error}", flush=True)
        print(f"SUMMARY\tbuild-provenance\t{len(passed)} passed\t0 failed\t1 blocked", flush=True)
        return 2
    except AssertionFailure as error:
        print(f"FAIL\tassertion\t{error}", flush=True)
        print(f"SUMMARY\tbuild-provenance\t{len(passed)} passed\t1 failed\t0 blocked", flush=True)
        return 1
    except Exception as error:
        traceback.print_exc()
        print(f"FAIL\tunexpected\t{type(error).__name__}: {error}", flush=True)
        print(f"SUMMARY\tbuild-provenance\t{len(passed)} passed\t1 failed\t0 blocked", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
