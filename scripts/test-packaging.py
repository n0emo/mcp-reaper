#!/usr/bin/env python3
"""Offline packaging and installer tests for DIST-01 and DIST-02.

Every test uses temporary scratch directories.  It never reads or writes the
user's REAPER profile.  ``--native-startup`` is an explicit opt-in that runs a
fixture startup script in a disposable profile when ``REAPER_EXE`` is set.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import urllib.parse
from unittest import mock
import zipfile


ROOT = Path(__file__).resolve().parents[1]
TARGET = "x86_64-unknown-linux-gnu"
COMMIT = "a" * 40
VERSION = "0.1.5"
find_lua = runpy.run_path(str(ROOT / "scripts/test-offline.py"))["find_lua"]


class BlockedPrerequisite(RuntimeError):
    pass


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


packaging = load_module("package_bridge", ROOT / "scripts/package-bridge.py")
installer = load_module("install_bridge", ROOT / "scripts/install-bridge.py")
provenance = load_module("source_provenance", ROOT / "scripts/source_provenance.py")
common = load_module("reaper_test_common", ROOT / "scripts/test-reaper.py")


def write_fixture_bridge(directory, *, modules=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    files = modules or {
        "mcp_reaper_bridge.lua": (
            'local json = dofile(source_directory .. "mcp_reaper_json.lua")\n'
            'return json and "bridge" or nil\n'
        ),
        "mcp_reaper_json.lua": "return {}\n",
        "mcp_reaper_extra.lua": "return 1\n",
    }
    for name, text in files.items():
        # Keep fixture bytes identical on every host.  Text-mode writes would
        # expand LF to CRLF on Windows and invalidate byte-level assertions.
        (directory / name).write_bytes(text.encode("utf-8"))
    return directory


def payload_from(directory, *, label="root"):
    return Path(directory)


def make_server_archive(path, *, target=TARGET, worker=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    executable = "mcp-reaper.exe" if "windows" in target else "mcp-reaper"
    data = b"fixture executable\n" + (b"artifact-worker\n" if worker else b"")
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"mcp-reaper-{target}/{executable}", data)
    else:
        with tarfile.open(path, "w:gz") as archive:
            info = tarfile.TarInfo(f"mcp-reaper-{target}/{executable}")
            info.size = len(data)
            import io
            archive.addfile(info, io.BytesIO(data))
    return path


def fake_binary(target, *, version=VERSION, source_sha256="b" * 64,
                base_commit=COMMIT, dirty=False, bridge_digest=None):
    platform = packaging.target_platform(target)
    if platform == ("macos", "arm64"):
        body = b"\xcf\xfa\xed\xfe" + (0x0100000C).to_bytes(4, "little") + b"\0" * 128
    elif platform == ("macos", "x86_64"):
        body = b"\xcf\xfa\xed\xfe" + (0x01000007).to_bytes(4, "little") + b"\0" * 128
    elif platform == ("linux", "arm64"):
        data = bytearray(b"\x7fELF" + b"\0" * 60)
        data[18:20] = (0xB7).to_bytes(2, "little")
        body = bytes(data)
    elif platform == ("linux", "x86_64"):
        data = bytearray(b"\x7fELF" + b"\0" * 60)
        data[18:20] = (0x3E).to_bytes(2, "little")
        body = bytes(data)
    elif platform in (("windows", "arm64"), ("windows", "x86_64")):
        data = bytearray(b"MZ" + b"\0" * 126)
        data[0x3C:0x40] = (64).to_bytes(4, "little")
        data[64:68] = b"PE\0\0"
        machine = 0xAA64 if platform[1] == "arm64" else 0x8664
        data[68:70] = machine.to_bytes(2, "little")
        data[88:90] = (0x20B).to_bytes(2, "little")  # PE32+
        body = bytes(data)
    else:
        raise AssertionError(f"no fixture binary for {target}")
    identity = {
        "schema_version": 1,
        "version": version,
        "target": target,
        "source": {
            "kind": packaging.BUILD_IDENTITY_KIND,
            "sha256": source_sha256,
            "base_commit": base_commit,
            "dirty": dirty,
        },
    }
    data = body + b"artifact-worker\n" + packaging.BUILD_IDENTITY_MARKER + json.dumps(
        identity, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    if bridge_digest is not None:
        data += b"MCP_REAPER_BRIDGE_MANIFEST_V1\n" + bridge_digest.encode("ascii") + b"\n"
    return data


def make_worker_package(scratch, *, target=None):
    target = target or installer._host_target()
    if target is None:
        raise AssertionError("the test host has no supported REAPER target")
    package = scratch / "worker-package"
    bridge = write_fixture_bridge(package / "bridge")
    executable = package / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    _, _, digest = installer._load_payload(bridge, version=VERSION)
    executable.write_bytes(fake_binary(target, bridge_digest=digest))
    packaging.write_worker_manifest(
        package / "artifact-worker.json", executable, target=target,
        version=VERSION, source_commit_value=COMMIT,
    )
    archive = scratch / f"mcp-reaper-{target}.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        for path in sorted(package.rglob("*")):
            output.add(path, arcname=str(Path(f"mcp-reaper-{target}") / path.relative_to(package)))
    return package, bridge, archive, target


def make_provision_source(scratch):
    target = installer._host_target()
    if target is None:
        raise AssertionError("the test host has no supported REAPER target")
    scratch.mkdir(parents=True, exist_ok=True)
    source = scratch / "provision-source"
    source.mkdir()
    bridge = write_fixture_bridge(source / "bridge")
    for command in (["git", "init", "-q"], ["git", "config", "user.name", "fixture"],
                    ["git", "config", "user.email", "fixture@example.invalid"],
                    ["git", "add", "-A"]):
        result = subprocess.run(command, cwd=source, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        assert_equal(result.returncode, 0, result.stderr)
    digest = provenance.canonical_source_digest(source)
    binary = scratch / "provision-binary" / (
        "mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    binary.parent.mkdir(parents=True)
    binary.write_bytes(fake_binary(target, source_sha256=digest,
                                   base_commit=None, dirty=True))
    return source, bridge, binary, target, digest


def write_fake_indexer(path, *, version="1.2.6", omit=None, fail=False, invalid_xml=False,
                       xml_encoding=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    script = f'''#!/usr/bin/env python3
import html, pathlib, re, sys
if "--version" in sys.argv:
    print("reapack-index {version}")
    sys.exit(0)
if {fail!r}:
    print("fixture indexer failure", file=sys.stderr)
    sys.exit(1)
args = sys.argv[1:]
output = pathlib.Path(args[args.index("--output") + 1])
if {invalid_xml!r}:
    output.write_text("<index>", encoding="utf-8")
    sys.exit(0)
xml_encoding = {xml_encoding!r}
if xml_encoding:
    output.write_text(f'<?xml version="1.0" encoding="{{xml_encoding}}"?>'
                      '<index version="1"></index>', encoding="ascii")
    sys.exit(0)
url_template = args[args.index("--url-template") + 1]
repo = pathlib.Path(args[-1])
category = repo / "mcp-reaper"
entry = category / "mcp_reaper_bridge.lua"
text = entry.read_text(encoding="utf-8")
version = re.search(r"@version\\s+(\\S+)", text).group(1)
modules = sorted(item.name for item in category.glob("*.lua") if item.name != entry.name)
omit = {omit!r} if {omit!r} else set()
modules = [item for item in modules if item not in omit]
def source_url(name):
    variables = {{"path": f"{{category.name}}/{{name}}", "version": version,
                 "package": f"{{category.name}}/{{entry.name}}"}}
    return html.escape(re.sub(r"\\$(path|version|package)\\b",
                              lambda match: variables[match[1]], url_template))

lines = ['<?xml version="1.0" encoding="utf-8"?>', '<index version="1" name="mcp-reaper">',
         '  <category name="mcp-reaper">',
         '    <reapack name="mcp_reaper_bridge.lua" type="script" desc="mcp-reaper bridge">',
         f'      <version name="{{version}}" author="Fixture">',
         f'        <source main="main">{{source_url(entry.name)}}</source>']
for module in modules:
    lines.append(f'        <source file="{{html.escape(module)}}">{{source_url(module)}}</source>')
lines += ['      </version>', '    </reapack>', '  </category>', '</index>', '']
output.write_text("\\n".join(lines), encoding="utf-8")
'''
    if os.name == "nt":
        path = path.with_suffix(".py")
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def assert_equal(actual, expected, message=""):
    if actual != expected:
        raise AssertionError(f"{message}: {actual!r} != {expected!r}")


def assert_true(value, message="condition failed"):
    if not value:
        raise AssertionError(message)


def assert_conflict(function, *args, **keyword):
    try:
        function(*args, **keyword)
    except installer.Conflict:
        return
    raise AssertionError("expected a Conflict")


def find_posix_bash():
    """Locate a bash that understands POSIX paths (never the WSL launcher)."""
    candidates = []
    configured = os.environ.get("MCP_REAPER_BASH")
    if configured:
        candidates.append(configured)
    if os.name == "nt":
        git = shutil.which("git.exe")
        if git:
            git_root = Path(git).resolve().parent.parent
            candidates.extend((git_root / "bin/bash.exe", git_root / "usr/bin/bash.exe"))
        candidates.extend([
            shutil.which("bash"),
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\msys64\usr\bin\bash.exe",
            r"C:\cygwin64\bin\bash.exe",
        ])
    else:
        candidates.append(shutil.which("bash") or "bash")
    for candidate in candidates:
        if not candidate:
            continue
        candidate = shutil.which(candidate) or candidate
        if os.name == "nt":
            path = Path(candidate).resolve()
            windows = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
            if path.is_relative_to(windows) or "windowsapps" in path.as_posix().lower().split("/"):
                continue
        try:
            result = subprocess.run(
                [candidate, "-c", "uname -s"], stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        system = result.stdout.strip().lower()
        if result.returncode == 0 and system:
            if os.name == "nt" and not system.startswith(("mingw", "msys", "cygwin")):
                continue
            return candidate
    return None


def write_payload(path, files):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (path / name).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def manifest_for(payload, version=VERSION):
    files = []
    for path in sorted(Path(payload).glob("*.lua")):
        data = path.read_bytes()
        files.append({
            "source": {"path": path.name, "bytes": len(data),
                       "sha256": packaging.sha256_bytes(data)},
            "destination": f"Scripts/mcp-reaper/{path.name}",
            "role": "bridge_entry" if path.name == packaging.ENTRY else "bridge_module",
        })
    return {
        "schema_version": 1,
        "name": "mcp-reaper",
        "version": version,
        "bridge_files": files,
    }


# --------------------------------------------------------------------------- #
# DIST-01 packaging
# --------------------------------------------------------------------------- #

def test_reapack_metadata_and_index(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    indexer = write_fake_indexer(scratch / "bin/reapack-index")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        indexer=indexer,
    )
    assert_equal(report["state"], "available")
    assert_equal(report["indexer"]["state"], "verified")
    assert_equal(report["companion"]["worker"]["state"], "advertised")
    assert_equal(report["companion"]["worker"]["protocol"], 1)
    assert_equal(report["companion"]["worker"]["verified"], False)
    assert_equal(report["companion"]["worker"]["enabled"], False)
    assert_equal(report["worker_verified"], False)
    assert_equal(report["bridge_module_count"], 2)
    metadata = read_json(output / f"mcp-reaper-{TARGET}.bridge-package.json")
    packaging.validate_package_metadata(metadata)
    assert_equal(metadata["server_target"], TARGET)
    assert_equal(metadata["startup"], "separate_opt_in")
    assert_equal(metadata["source_commit"], COMMIT)
    assert_equal(metadata["reapack_category"], "mcp-reaper")
    roles = [record["role"] for record in metadata["bridge_files"]]
    assert_equal(roles.count("bridge_entry"), 1)
    assert_equal(roles.count("bridge_module"), 2)
    destinations = [record["destination"] for record in metadata["bridge_files"]]
    assert_equal(len(destinations), len(set(item.casefold() for item in destinations)))
    assert_true(all(item.startswith("Scripts/mcp-reaper/") for item in destinations))
    manifest = read_json(output / f"mcp-reaper-{TARGET}.bridge-package-manifest.json")
    assert_equal({record["source"]["path"] for record in manifest["bridge_files"]},
                 {"mcp_reaper_bridge.lua", "mcp_reaper_json.lua", "mcp_reaper_extra.lua"})
    repo = output / f"reapack-{VERSION}"
    entry = (repo / "mcp-reaper/mcp_reaper_bridge.lua").read_text(encoding="utf-8")
    assert_true(f"-- @version {VERSION}" in entry)
    assert_true("--   [main=main] mcp_reaper_bridge.lua" in entry)
    assert_true("--   [nomain] mcp_reaper_json.lua" in entry)
    assert_true("--   [nomain] mcp_reaper_extra.lua" in entry)
    for record in metadata["bridge_files"]:
        name = record["source"]["path"]
        data = (repo / "mcp-reaper" / name).read_bytes()
        assert_equal(packaging.sha256_bytes(data), record["source"]["sha256"], name)
    # Every support module is byte-identical to its source.  Standalone
    # discovery is prevented by --ignore, not by mutating shipped module bytes.
    for name in ("mcp_reaper_json.lua", "mcp_reaper_extra.lua"):
        assert_equal((repo / "mcp-reaper" / name).read_bytes(),
                     (bridge / name).read_bytes(), name)
    index = report["indexer"]
    assert_equal(index["main"], ["mcp_reaper_bridge.lua"])
    assert_equal(index["support_files"], ["mcp_reaper_extra.lua", "mcp_reaper_json.lua"])
    assert_equal(index["main_actions"], ["mcp_reaper_bridge.lua"])
    assert_equal(index["library_actions"], [])
    assert_equal(set(index["files"]),
                 {"mcp_reaper_bridge.lua", "mcp_reaper_json.lua", "mcp_reaper_extra.lua"})
    archive_path = output / f"mcp-reaper-{TARGET}.bridge-reapack.tar.gz"
    assert_true(archive_path.is_file())
    with tarfile.open(archive_path) as release:
        members = {member.name for member in release.getmembers() if member.isfile()}
    assert_true(not any(name.endswith("/.mcp-reaper-generated") for name in members))
    assert_true(not any("/.git/" in name or name.startswith(".git/") for name in members))
    assert_equal(members, {"index.xml", "mcp-reaper/mcp_reaper_bridge.lua",
                           "mcp-reaper/mcp_reaper_json.lua",
                           "mcp-reaper/mcp_reaper_extra.lua"})
    # Internal staging markers remain available for rebuilds, but are not published.
    assert_true((repo / ".git").is_dir())
    assert_true((repo / ".mcp-reaper-generated").is_file())
    assert_true((output / f"reapack-public-{VERSION}/index.xml").is_file())
    assert_true(not (output / f"reapack-public-{VERSION}/.git").exists())
    assert_true((output / f"mcp-reaper-{TARGET}.bridge-companion.json").is_file())
    # A rebuild reuses the internal staging marker but still publishes a clean tree.
    rebuilt = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        indexer=indexer,
    )
    assert_equal(rebuilt["state"], "available")
    with tarfile.open(archive_path) as release:
        rebuilt_members = {member.name for member in release.getmembers() if member.isfile()}
    assert_equal(rebuilt_members, members)
    assert_true((repo / ".mcp-reaper-generated").is_file())


def test_missing_indexer_is_blocked(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        indexer=scratch / "missing-reapack-index",
    )
    assert_equal(report["state"], "blocked")
    assert_equal(report["indexer"]["state"], "blocked")
    assert_true("1.2.6" in report["indexer"]["reason"])
    # Offline source/archive generation is still available for inspection.
    assert_true((output / f"mcp-reaper-{TARGET}.bridge-reapack.tar.gz").is_file())
    try:
        packaging.build(
            output=output / "strict", bridge_dir=bridge, version=VERSION,
            source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
            indexer=scratch / "missing-reapack-index", strict=True,
        )
    except packaging.PackageError:
        pass
    else:
        raise AssertionError("strict packaging accepted a missing indexer")


def test_wrong_indexer_version_is_blocked(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    indexer = write_fake_indexer(scratch / "bin/reapack-index", version="1.2.5")
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        indexer=indexer,
    )
    assert_equal(report["state"], "blocked")
    assert_true("1.2.6" in report["indexer"]["reason"])


def test_incomplete_index_is_rejected(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    indexer = write_fake_indexer(scratch / "bin/reapack-index", omit="mcp_reaper_extra.lua")
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        indexer=indexer,
    )
    assert_equal(report["state"], "failed")
    assert_equal(report["indexer"]["state"], "failed")
    assert_true("incomplete" in report["indexer"]["reason"])


def test_executed_indexer_failures_are_reported(scratch):
    bridge = write_fixture_bridge(scratch / "bridge")
    for label, flags, reason in (
            ("rebuild-failure", {"fail": True}, "did not generate"),
            ("invalid-xml", {"invalid_xml": True}, "not valid XML"),
            ("unknown-encoding", {"xml_encoding": "x-unknown"}, "not valid XML"),
            ("shift-jis-encoding", {"xml_encoding": "shift_jis"}, "not valid XML")):
        indexer = write_fake_indexer(scratch / label / "reapack-index", **flags)
        output = scratch / label / "dist"
        options = dict(output=output, bridge_dir=bridge, version=VERSION,
                       source_commit_value=COMMIT, server_target=TARGET, indexer=indexer)
        report = packaging.build(**options)
        assert_equal(report["state"], "failed")
        assert_equal(report["indexer"]["state"], "failed")
        assert_equal(report["blocked"], ["companion"])
        assert_true(reason in report["indexer"]["reason"], report["indexer"])
        assert_equal(report["publication_tree"], None)
        written = read_json(output / f"mcp-reaper-{TARGET}.bridge-companion.json")
        assert_equal((written["state"], written["indexer"]["state"]), ("failed", "failed"))
        try:
            packaging.build(**options, strict=True)
        except packaging.PackageError as error:
            assert_true("validation failed" in str(error), error)
        else:
            raise AssertionError("strict packaging accepted a failed indexer")


def test_missing_companion_is_blocked(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    indexer = write_fake_indexer(scratch / "bin/reapack-index")
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_target=TARGET, indexer=indexer,
    )
    assert_equal(report["state"], "blocked")
    assert_equal(report["companion"]["state"], "blocked")
    metadata = read_json(output / f"mcp-reaper-{TARGET}.bridge-package.json")
    packaging.validate_package_metadata(metadata)


def test_worker_identity_can_be_blocked(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    indexer = write_fake_indexer(scratch / "bin/reapack-index")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz",
                                  worker=False)
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        indexer=indexer,
    )
    assert_equal(report["companion"]["state"], "blocked")
    assert_equal(report["companion"]["worker"]["state"], "blocked")
    assert_true("artifact-worker" in report["companion"]["worker"]["reason"])


def test_public_mode_refuses_local_and_staging_commit_templates(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    indexer = write_fake_indexer(scratch / "bin/reapack-index")
    base = {
        "output": output, "bridge_dir": bridge, "version": VERSION,
        "source_commit_value": COMMIT, "server_archive": archive,
        "server_target": TARGET, "indexer": indexer, "public": True,
    }
    for template, fragments in (
        (None, "requires an immutable hosted --url-template"),
        ("file:///tmp/reapack/$path", "https://"),
        ("http://localhost/reapack/$path", "https://"),
        ("https://127.0.0.1/reapack/$path", "private or non-routable"),
        ("https://example.invalid/reapack/$commit", "$commit"),
        ("https://example.invalid/reapack/static.lua", "$path"),
    ):
        try:
            packaging.build(**base, url_template=template)
        except packaging.PackageError as error:
            assert_true(fragments in str(error), f"{template}: {error}")
        else:
            raise AssertionError(f"public packaging accepted unsafe template {template!r}")


def test_public_mode_verifies_hosted_bytes(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    indexer = write_fake_indexer(scratch / "bin/reapack-index")
    original_fetch = packaging._fetch_url

    def hosted(url):
        name = Path(urllib.parse.urlsplit(url).path).name
        return (output / f"reapack-{VERSION}" / "mcp-reaper" / name).read_bytes()

    packaging._fetch_url = hosted
    try:
        report = packaging.build(
            output=output, bridge_dir=bridge, version=VERSION,
            source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
            indexer=indexer, url_template="https://example.invalid/reapack/$path",
            public=True,
        )
        assert_equal(report["public"]["state"], "verified")
        assert_equal(report["public"]["files"], 3)
        assert_equal(report["state"], "available")

        def tampered(url):
            name = Path(urllib.parse.urlsplit(url).path).name
            data = hosted(url)
            return data + b"-- tampered\n" if name == "mcp_reaper_json.lua" else data

        packaging._fetch_url = tampered
        try:
            packaging.build(
                output=scratch / "dist-tampered", bridge_dir=bridge, version=VERSION,
                source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
                indexer=indexer, url_template="https://example.invalid/reapack/$path",
                public=True,
            )
        except packaging.PackageError as error:
            assert_true("does not match the exact generated bytes" in str(error), error)
        else:
            raise AssertionError("public packaging accepted a mismatched hosted body")
    finally:
        packaging._fetch_url = original_fetch


def test_name_collisions_and_missing_references_are_rejected(scratch):
    collision = scratch / "collision"
    write_fixture_bridge(collision, modules={
        "mcp_reaper_bridge.lua": "return true\n",
        "Foo.lua": "return 1\n",
        "foo.lua": "return 2\n",
    })
    # A case-insensitive scratch filesystem cannot hold both names at once.
    if (collision / "Foo.lua").exists() and (collision / "foo.lua").exists() \
            and not os.path.samefile(collision / "Foo.lua", collision / "foo.lua"):
        try:
            packaging.discover_bridge_files(collision)
        except packaging.PackageError as error:
            assert_true("collide" in str(error).lower())
        else:
            raise AssertionError("case-folded module collision was accepted")

    missing = scratch / "missing"
    write_fixture_bridge(missing, modules={
        "mcp_reaper_bridge.lua": 'dofile("mcp_reaper_absent.lua")\n',
        "mcp_reaper_json.lua": "return {}\n",
    })
    try:
        packaging.discover_bridge_files(missing)
    except packaging.PackageError as error:
        assert_true("missing" in str(error).lower())
    else:
        raise AssertionError("missing module reference was accepted")

    unsafe = scratch / "unsafe"
    write_fixture_bridge(unsafe, modules={
        "mcp_reaper_bridge.lua": "return true\n",
        "bad name.lua": "return true\n",
    })
    try:
        packaging.discover_bridge_files(unsafe)
    except packaging.PackageError:
        pass
    else:
        raise AssertionError("unsafe module name was accepted")

    bridge = write_fixture_bridge(scratch / "version")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    try:
        packaging.build(
            output=scratch / "dist", bridge_dir=bridge, version="v1.2.3",
            source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        )
    except packaging.PackageError:
        pass
    else:
        raise AssertionError("invalid package version was accepted")


def test_reaperpkg_adapter(scratch):
    output = scratch / "dist"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=TARGET,
        package_format="ReaperPkg",
    )
    assert_equal(report["indexer"]["state"], "untested")
    assert_equal(report["state"], "unqualified")
    assert_equal(report["native_import"]["qualified"], False)
    assert_true("reaperpkg_native_import" in report["blocked"])
    try:
        packaging.build(
            output=output / "strict", bridge_dir=bridge, version=VERSION,
            source_commit_value=COMMIT, server_archive=archive,
            server_target=TARGET, package_format="ReaperPkg", strict=True,
        )
    except packaging.PackageError:
        pass
    else:
        raise AssertionError("strict ReaperPkg output claimed native qualification")
    package = output / f"mcp-reaper-{TARGET}.ReaperPkg"
    with zipfile.ZipFile(package) as zipped:
        names = zipped.namelist()
        info = zipped.read("reaper-package-info.txt").decode("utf-8")
        entry = zipped.read("Scripts/mcp-reaper/mcp_reaper_bridge.lua").decode("utf-8")
    assert_equal(info.count("SCRIPT_NO_REG"), 2)
    assert_true("NAME \"mcp-reaper bridge\"" in info)
    assert_true("Scripts/mcp-reaper/mcp_reaper_json.lua" in names)
    assert_true("-- @version" in entry)
    metadata = read_json(output / f"mcp-reaper-{TARGET}.bridge-package.json")
    assert_equal(metadata["format"], "ReaperPkg")
    assert_true("reapack_category" not in metadata)


def test_packaging_cli(scratch):
    output = scratch / "dist space é %MCP_INDEXER_ARGUMENT%"
    bridge = write_fixture_bridge(scratch / "bridge")
    archive = make_server_archive(scratch / "server/mcp-reaper-x86_64-unknown-linux-gnu.tar.gz")
    indexer = write_fake_indexer(scratch / "bin space é %MCP_INDEXER_ARGUMENT%/reapack-index")
    template = "https://example.invalid/café/%MCP_INDEXER_ARGUMENT%/$path?first=1&second=2"
    command = [
        sys.executable, str(ROOT / "scripts/package-bridge.py"),
        "--format", "ReaPack", "--output", str(output),
        "--bridge-dir", str(bridge), "--version", VERSION,
        "--source-commit", COMMIT, "--server-archive", str(archive),
        "--server-target", TARGET, "--indexer", str(indexer), "--url-template", template, "--strict",
    ]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "MCP_INDEXER_ARGUMENT": "unexpected-expansion"})
    assert_equal(result.returncode, 0, result.stderr)
    report = json.loads(result.stdout)
    assert_equal(report["indexer"]["state"], "verified")
    index = output / f"reapack-{VERSION}" / "index.xml"
    assert_true("café/%MCP_INDEXER_ARGUMENT%/mcp-reaper/mcp_reaper_bridge.lua" in
                index.read_text(encoding="utf-8"))
    if os.name == "nt":
        wrapper = indexer.with_suffix(".cmd")
        wrapper.write_text("@exit /b 99\r\n", encoding="ascii")
        assert_true("batch wrapper" in packaging._run_indexer(
            wrapper, output, index, version=VERSION, entry=packaging.ENTRY, modules=())["reason"])


# --------------------------------------------------------------------------- #
# DIST-02 installer
# --------------------------------------------------------------------------- #

def bridge_payload(scratch, *, version=VERSION, modules=None):
    directory = write_fixture_bridge(scratch / f"payload-{version}", modules=modules)
    return directory


def receipt_path(resource):
    return Path(resource) / ".mcp-reaper/install-receipt.json"


def startup_path(resource):
    return Path(resource) / "Scripts/__startup.lua"


def payload_path(resource, name="mcp_reaper_json.lua"):
    return Path(resource) / "Scripts/mcp-reaper" / name


def test_fresh_install_defaults_startup_off(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="fresh")
    report = installer.install(resource, payload, version=VERSION)
    assert_true(report["ok"])
    assert_true(not startup_path(resource).exists(), "default installation created a startup file")
    receipt = read_json(receipt_path(resource))
    installer.validate_receipt(receipt)
    assert_equal(receipt["startup"]["state"], "disabled")
    assert_equal(receipt["startup"]["original_file"], "absent")
    for path in payload.glob("*.lua"):
        installed = payload_path(resource, path.name)
        assert_equal(installed.read_bytes(), path.read_bytes(), path.name)
        if os.name == "posix":
            assert_equal(stat.S_IMODE(installed.stat().st_mode) & 0o077, 0, path.name)
    again = installer.install(resource, payload, version=VERSION)
    assert_true(again["unchanged"])
    assert_equal(read_json(receipt_path(resource)), receipt)


def test_startup_opt_in_out_absent(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="optin")
    report = installer.install(resource, payload, version=VERSION, startup=True)
    assert_equal(report["startup"]["state"], "inserted")
    assert_equal(report["startup"]["original_file"], "absent")
    data = startup_path(resource).read_bytes()
    text = data.decode("utf-8")
    assert_equal(text.count("mcp-reaper managed startup v1 BEGIN"), 1)
    assert_equal(text.count("mcp-reaper managed startup v1 END"), 1)
    assert_true("pcall(dofile" in text)
    assert_true(str(payload_path(resource, "mcp_reaper_bridge.lua")) in text)
    before = data
    installer.install(resource, payload, version=VERSION, startup=True)
    assert_equal(startup_path(resource).read_bytes(), before, "repeated install duplicated the block")
    report = installer.uninstall(resource)
    assert_true(report["ok"])
    assert_true(not startup_path(resource).exists(), "originally absent startup file was not removed")
    assert_true(not receipt_path(resource).exists())
    assert_true(not payload_path(resource).exists())


def test_startup_preserves_bom_crlf_and_custom_code(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    custom = b"\xef\xbb\xbf-- custom header\r\nlocal unrelated = {a = 1}\r\n-- trailing\r\n"
    startup_path(resource).parent.mkdir(parents=True)
    startup_path(resource).write_bytes(custom)
    payload = bridge_payload(scratch, version="custom")
    report = installer.install(resource, payload, version=VERSION, startup=True)
    assert_equal(report["startup"]["encoding"], "utf8_bom")
    assert_equal(report["startup"]["newline"], "crlf")
    installed = startup_path(resource).read_bytes()
    assert_true(installed.startswith(b"\xef\xbb\xbf-- mcp-reaper managed startup v1 BEGIN"))
    outside = installed[len(b"\xef\xbb\xbf"):]
    assert_true(b"-- custom header\r\n" in outside)
    assert_true(b"local unrelated = {a = 1}\r\n" in outside)
    assert_true(b"-- trailing\r\n" in outside)
    assert_true(b"\n" not in outside.replace(b"\r\n", b""), "inserted block introduced a bare LF")
    installer.uninstall(resource)
    assert_equal(startup_path(resource).read_bytes(), custom, "startup preimage was not byte-identical")


def test_startup_preserves_mixed_newlines_and_early_return(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    custom = b"-- one\n-- two\r\nlocal x = 1\r\nreturn\r\n"
    startup_path(resource).parent.mkdir(parents=True)
    startup_path(resource).write_bytes(custom)
    payload = bridge_payload(scratch, version="mixed")
    report = installer.install(resource, payload, version=VERSION, startup=True)
    assert_equal(report["startup"]["newline"], "crlf")
    installed = startup_path(resource).read_bytes()
    assert_true(installed.startswith(b"-- mcp-reaper managed startup v1 BEGIN"))
    assert_true(installed.endswith(b"-- one\n-- two\r\nlocal x = 1\r\nreturn\r\n"))
    assert_true(installed.index(b"mcp-reaper managed startup v1 BEGIN") < installed.index(b"return"))
    lua, _ = find_lua()
    if lua:
        result = subprocess.run(
            [lua, "-e", 'assert(loadfile(os.getenv("MCP_REAPER_STARTUP_FILE")))'],
            env={**os.environ, "MCP_REAPER_STARTUP_FILE": str(startup_path(resource))},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10,
        )
        assert_equal(result.returncode, 0, result.stderr)
    installer.uninstall(resource)
    assert_equal(startup_path(resource).read_bytes(), custom)


def test_startup_after_shebang(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    custom = b"#!/usr/bin/env lua\n-- header\nreturn 1\n"
    startup_path(resource).parent.mkdir(parents=True)
    startup_path(resource).write_bytes(custom)
    payload = bridge_payload(scratch, version="shebang")
    installer.install(resource, payload, version=VERSION, startup=True)
    installed = startup_path(resource).read_bytes()
    assert_true(installed.startswith(b"#!/usr/bin/env lua\n-- mcp-reaper managed startup v1 BEGIN"))
    installer.uninstall(resource)
    assert_equal(startup_path(resource).read_bytes(), custom)


def test_unsupported_startup_encoding_fails_closed(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    custom = b"\xff\xfe-\x00-\x00 \x00u\x00n\x00s\x00u\x00p\x00p\x00o\x00r\x00t\x00e\x00d\x00"
    startup_path(resource).parent.mkdir(parents=True)
    startup_path(resource).write_bytes(custom)
    payload = bridge_payload(scratch, version="encoding")
    # Default startup-off installation leaves the unsupported file untouched.
    installer.install(resource, payload, version=VERSION)
    assert_equal(startup_path(resource).read_bytes(), custom)
    assert_equal(read_json(receipt_path(resource))["startup"]["state"], "disabled")
    assert_conflict(installer.install, resource, payload, version=VERSION, startup=True)
    assert_equal(startup_path(resource).read_bytes(), custom)
    # Uninstall removes payload but still leaves the unsupported file alone.
    installer.uninstall(resource)
    assert_equal(startup_path(resource).read_bytes(), custom)


def test_adopt_existing_manual_installation(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="adopt")
    destination = Path(resource) / "Scripts/mcp-reaper"
    destination.mkdir(parents=True)
    for path in payload.glob("*.lua"):
        shutil.copyfile(path, destination / path.name)
    assert_conflict(installer.install, resource, payload, version=VERSION)
    report = installer.install(resource, payload, version=VERSION, adopt_existing=True)
    assert_true(report["ok"])
    assert_equal(read_json(receipt_path(resource))["startup"]["state"], "disabled")
    for path in payload.glob("*.lua"):
        assert_equal((destination / path.name).read_bytes(), path.read_bytes())


def test_upgrade_and_uninstall_only_unchanged_owned_files(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload_v1 = bridge_payload(scratch, version="upgrade-v1", modules={
        "mcp_reaper_bridge.lua": 'dofile("mcp_reaper_keep.lua")\ndofile("mcp_reaper_retired.lua")\n',
        "mcp_reaper_keep.lua": "return 1\n",
        "mcp_reaper_retired.lua": "return 2\n",
    })
    installer.install(resource, payload_v1, version="0.1.4", startup=True)
    startup_before = startup_path(resource).read_bytes()
    payload_v2 = bridge_payload(scratch, version="upgrade-v2", modules={
        "mcp_reaper_bridge.lua": 'dofile("mcp_reaper_keep.lua")\ndofile("mcp_reaper_new.lua")\n',
        "mcp_reaper_keep.lua": "return 10\n",
        "mcp_reaper_new.lua": "return 3\n",
    })
    report = installer.install(resource, payload_v2, version=VERSION, startup=None)
    assert_true(report["ok"])
    receipt = read_json(receipt_path(resource))
    assert_equal(receipt["package_version"], VERSION)
    assert_equal(receipt["startup"]["state"], "existing_managed")
    assert_equal(startup_path(resource).read_bytes(), startup_before)
    assert_true(not payload_path(resource, "mcp_reaper_retired.lua").exists())
    assert_equal(payload_path(resource, "mcp_reaper_keep.lua").read_bytes(), b"return 10\n")
    assert_equal(payload_path(resource, "mcp_reaper_new.lua").read_bytes(), b"return 3\n")
    owned = {record["path"] for record in receipt["owned_files"]}
    assert_equal(owned, {
        "Scripts/mcp-reaper/mcp_reaper_bridge.lua",
        "Scripts/mcp-reaper/mcp_reaper_keep.lua",
        "Scripts/mcp-reaper/mcp_reaper_new.lua",
    })
    # A local edit is preserved; unchanged owned files are removed.
    payload_path(resource, "mcp_reaper_keep.lua").write_text("-- local edit\n", encoding="utf-8")
    report = installer.uninstall(resource)
    assert_true(report["ok"])
    assert_equal(report["preserved"], ["Scripts/mcp-reaper/mcp_reaper_keep.lua"])
    assert_equal(payload_path(resource, "mcp_reaper_keep.lua").read_text(encoding="utf-8"), "-- local edit\n")
    assert_true(not payload_path(resource, "mcp_reaper_bridge.lua").exists())
    assert_true(not startup_path(resource).exists(), "opt-in startup file was not removed")
    assert_true(not receipt_path(resource).exists())


def test_upgrade_conflict_and_explicit_replace(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload_v1 = bridge_payload(scratch, version="conflict-v1")
    installer.install(resource, payload_v1, version="0.1.4")
    modified = payload_path(resource, "mcp_reaper_json.lua")
    modified.write_text("-- local modification\n", encoding="utf-8")
    payload_v2 = bridge_payload(scratch, version="conflict-v2", modules={
        "mcp_reaper_bridge.lua": 'dofile("mcp_reaper_json.lua")\n-- v2\n',
        "mcp_reaper_json.lua": "return {version = 2}\n",
        "mcp_reaper_extra.lua": "return 2\n",
    })
    assert_conflict(installer.install, resource, payload_v2, version=VERSION)
    assert_equal(modified.read_text(encoding="utf-8"), "-- local modification\n")
    assert_equal(read_json(receipt_path(resource))["package_version"], "0.1.4")
    report = installer.install(resource, payload_v2, version=VERSION, replace_modified=True)
    assert_true(report["ok"])
    assert_equal(modified.read_bytes(), (payload_v2 / "mcp_reaper_json.lua").read_bytes())


def test_interrupted_transaction_resumes(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload_v1 = bridge_payload(scratch, version="resume-v1")
    installer.install(resource, payload_v1, version="0.1.4")
    payload_v2 = bridge_payload(scratch, version="resume-v2", modules={
        "mcp_reaper_bridge.lua": 'dofile("mcp_reaper_json.lua")\n-- v2\n',
        "mcp_reaper_json.lua": "return {version = 2}\n",
        "mcp_reaper_extra.lua": "return 2\n",
    })
    original_replace = installer._atomic_replace
    calls = {"count": 0}

    def fail_once(source, destination, **kwargs):
        destination = Path(destination)
        if destination.parent.name == "mcp-reaper" and destination.suffix == ".lua":
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("simulated interruption")
        return original_replace(source, destination, **kwargs)

    installer._atomic_replace = fail_once
    try:
        try:
            installer.install(resource, payload_v2, version=VERSION)
        except RuntimeError:
            pass
        else:
            raise AssertionError("simulated interruption did not abort the transaction")
    finally:
        installer._atomic_replace = original_replace
    journals = list((Path(resource) / ".mcp-reaper/transactions").glob("*/transaction.json"))
    assert_equal(len(journals), 1)
    report = installer.install(resource, payload_v2, version=VERSION)
    assert_true(report["ok"])
    assert_true(report["recovered"])
    assert_equal(payload_path(resource, "mcp_reaper_json.lua").read_bytes(),
                 (payload_v2 / "mcp_reaper_json.lua").read_bytes())
    assert_true(not list((Path(resource) / ".mcp-reaper/transactions").glob("*/transaction.json")))


def test_recovery_refuses_changed_preimage(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload_v1 = bridge_payload(scratch, version="blocked-v1")
    installer.install(resource, payload_v1, version="0.1.4")
    payload_v2 = bridge_payload(scratch, version="blocked-v2", modules={
        "mcp_reaper_bridge.lua": 'dofile("mcp_reaper_json.lua")\n-- v2\n',
        "mcp_reaper_json.lua": "return {version = 2}\n",
        "mcp_reaper_extra.lua": "return 2\n",
    })
    original_replace = installer._atomic_replace
    calls = {"count": 0}

    def fail_first(source, destination, **kwargs):
        destination = Path(destination)
        if destination.parent.name == "mcp-reaper" and destination.suffix == ".lua":
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("simulated interruption")
        return original_replace(source, destination, **kwargs)

    installer._atomic_replace = fail_first
    try:
        try:
            installer.install(resource, payload_v2, version=VERSION)
        except RuntimeError:
            pass
    finally:
        installer._atomic_replace = original_replace
    # Change a file that the interrupted transaction had not applied yet.
    payload_path(resource, "mcp_reaper_extra.lua").write_text("-- unrelated edit\n", encoding="utf-8")
    assert_conflict(installer.install, resource, payload_v2, version=VERSION)
    assert_equal(payload_path(resource, "mcp_reaper_extra.lua").read_text(encoding="utf-8"),
                 "-- unrelated edit\n")


def test_worker_source_symlinks_and_parent_swaps_are_rejected(scratch):
    package, bridge, archive, target = make_worker_package(scratch)
    executable = package / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    manifest = package / "artifact-worker.json"
    external = scratch / "external-worker"
    external.mkdir()
    real_manifest = external / "artifact-worker.json"
    real_binary = external / executable.name
    shutil.move(str(manifest), real_manifest)
    shutil.move(str(executable), real_binary)

    # External manifest link: never follow it.
    os.symlink(real_manifest, manifest)
    resource = scratch / "resource"
    resource.mkdir()
    report = installer.install(resource, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    assert_true(not (Path(resource) / "Scripts/mcp-reaper/bin").exists())
    resource2 = scratch / "resource2"
    resource2.mkdir()
    assert_conflict(installer.install, resource2, bridge, version=VERSION, companion="auto")

    # Restore a real manifest but link the binary outside the documented root.
    manifest.unlink()
    shutil.copyfile(real_manifest, manifest)
    os.symlink(real_binary, executable)
    resource3 = scratch / "resource3"
    resource3.mkdir()
    report = installer.install(resource3, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    resource4 = scratch / "resource4"
    resource4.mkdir()
    assert_conflict(installer.install, resource4, bridge, version=VERSION, companion="auto")

    # A linked parent component is rejected before the final binary is opened.
    parent_package = scratch / "parent-package"
    parent_bridge = write_fixture_bridge(parent_package / "bridge")
    outside = scratch / "outside-bin"
    outside.mkdir()
    outside_binary = outside / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    outside_binary.write_bytes(real_binary.read_bytes())
    packaging.write_worker_manifest(
        outside / "artifact-worker.json", outside_binary, target=target,
        version=VERSION, source_commit_value=COMMIT,
    )
    os.symlink(outside, parent_package / "linked")
    resource5 = scratch / "resource5"
    resource5.mkdir()
    assert_conflict(
        installer.install, resource5, parent_bridge, version=VERSION,
        companion=parent_package / "linked" / outside_binary.name,
        companion_manifest=parent_package / "linked" / "artifact-worker.json",
    )
    assert_true(not (Path(resource5) / "Scripts/mcp-reaper/bin").exists())


def test_packaged_worker_manifest_and_optional_install(scratch):
    package, bridge, archive, target = make_worker_package(scratch)
    output = scratch / "dist"
    report = packaging.build(
        output=output, bridge_dir=bridge, version=VERSION,
        source_commit_value=COMMIT, server_archive=archive, server_target=target,
        package_format="ReaperPkg",
    )
    assert_equal(report["companion"]["worker"]["state"], "packaged")
    assert_equal(report["companion"]["worker"]["identity_verified"], True)
    assert_equal(report["companion"]["worker"]["verified"], False)
    assert_equal(report["companion"]["worker"]["enabled"], False)
    assert_equal(report["companion"]["manifest_state"], "verified")

    # A normal archive-paired helper is verified by default but is not installed.
    resource = scratch / "resource"
    resource.mkdir()
    report = installer.install(resource, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "verified_adjacent")
    assert_true(not (Path(resource) / "Scripts/mcp-reaper/bin").exists())
    assert_true(not (Path(resource) / ".mcp-reaper/artifact-worker-receipt.json").exists())
    assert_true(not startup_path(resource).exists())

    # Installation is opt-in; no code from the binary is executed.
    report = installer.install(resource, bridge, version=VERSION, companion="auto")
    assert_equal(report["companion"]["state"], "installed")
    binary = Path(resource) / "Scripts/mcp-reaper/bin" / Path(package / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")).name
    assert_true(binary.is_file())
    installed_manifest = read_json(Path(resource) / "Scripts/mcp-reaper/artifact-worker.json")
    assert_equal(installed_manifest["path"], installed_manifest["path"].replace("\\", "/"))
    assert_equal(installed_manifest["owner"]["kind"], "mcp-reaper-install")
    assert_equal(installed_manifest["owner"]["install_id"], report["install_id"])
    receipt = read_json(Path(resource) / ".mcp-reaper/artifact-worker-receipt.json")
    assert_equal(receipt["executable_sha256"], packaging.sha256_file(binary))
    assert_equal(receipt["manifest_path"], "Scripts/mcp-reaper/artifact-worker.json")
    status = installer.status(resource)
    assert_equal(status["artifact_worker"]["worker_protocol"], 1)
    installer.uninstall(resource)
    assert_true(not binary.exists())
    assert_true(not (Path(resource) / "Scripts/mcp-reaper/artifact-worker.json").exists())
    assert_true(not (Path(resource) / ".mcp-reaper/artifact-worker-receipt.json").exists())


def test_private_worker_provision_helper_and_receipt_binding(scratch):
    source_root, bridge, executable, target, source_digest = make_provision_source(scratch)
    resource = scratch / "resource"
    resource.mkdir()
    report = installer.provision_private_worker(
        resource, bridge, executable, target=target, version=VERSION,
        source_commit_value=None, source_root=source_root)
    assert_equal(report["source_sha256"], source_digest)
    assert_equal(report["source_root"], str(Path(source_root).resolve()))
    source_directory = Path(report["source_directory"])
    assert_equal(source_directory, (Path(resource) / "Scripts/mcp-reaper").resolve())
    manifest = read_json(source_directory / "artifact-worker.json")
    receipt = read_json(Path(resource) / ".mcp-reaper/artifact-worker-receipt.json")
    binary = source_directory / manifest["path"]
    assert_equal(manifest["owner"]["kind"], "mcp-reaper-install")
    assert_equal(manifest["owner"]["install_id"], receipt["install_id"])
    assert_equal(receipt["install_id"], report["install_id"])
    assert_equal(receipt["resource_identity"], installer.resource_identity(resource))
    assert_equal(receipt["manifest_path"], "Scripts/mcp-reaper/artifact-worker.json")
    assert_equal(receipt["manifest_sha256"], packaging.sha256_file(source_directory / "artifact-worker.json"))
    assert_equal(receipt["executable_path"], "Scripts/mcp-reaper/bin/" + binary.name)
    assert_equal(receipt["executable_sha256"], packaging.sha256_file(binary))
    assert_equal(receipt["target"], target)
    assert_equal(receipt["worker_protocol"], 1)
    assert_equal(manifest["sha256"], receipt["executable_sha256"])
    assert_equal(manifest["target"], receipt["target"])
    assert_equal(manifest["owner"]["resource_identity"], receipt["resource_identity"])
    binding = {
        "expected_install_id": receipt["install_id"],
        "expected_resource_identity": receipt["resource_identity"],
        "expected_manifest_sha256": receipt["manifest_sha256"],
        "expected_executable_sha256": receipt["executable_sha256"],
        "expected_target": receipt["target"],
        "expected_bridge_version": receipt["bridge_version"],
    }
    installer.validate_worker_receipt(receipt, **binding)
    # The host may itself be x86_64 Linux, so choose any different supported
    # target rather than assuming one particular value is foreign.
    other_target = next(t for t in installer.TARGETS if t != receipt["target"])
    for field, value in (("install_id", "other-install"),
                         ("manifest_sha256", "0" * 64),
                         ("target", other_target)):
        tampered = dict(receipt)
        tampered[field] = value
        if field == "install_id":
            tampered["owner"] = dict(receipt["owner"], install_id=value)
        try:
            installer.validate_worker_receipt(tampered, **binding)
        except installer.Conflict:
            pass
        else:
            raise AssertionError(f"worker receipt accepted tampered {field}")
    main = read_json(Path(resource) / ".mcp-reaper/install-receipt.json")
    assert_equal(main["source"]["kind"], "artifact-worker")
    assert_equal(main["source"]["executable_sha256"], receipt["executable_sha256"])
    assert_equal(main["source"]["build"], receipt["build"])
    assert_equal(main["source"]["build"]["source"]["sha256"], source_digest)
    binding = installer.validate_worker_against_main(resource)
    assert_equal(binding["worker"]["install_id"], main["install_id"])
    # A self-consistent worker-only replacement still disagrees with the main receipt.
    tampered = dict(receipt)
    tampered["install_id"] = "worker-only-install"
    tampered["owner"] = dict(receipt["owner"], install_id="worker-only-install")
    receipt_path = Path(resource) / ".mcp-reaper/artifact-worker-receipt.json"
    receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert_conflict(installer.validate_worker_against_main, resource)
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    main_path = Path(resource) / ".mcp-reaper/install-receipt.json"
    main_tampered = read_json(main_path)
    main_tampered["owned_files"][0]["sha256"] = "0" * 64
    main_tampered["manifest_sha256"] = "0" * 64
    main_path.write_text(json.dumps(main_tampered), encoding="utf-8")
    assert_conflict(installer.validate_worker_against_main, resource)
    main_path.write_text(json.dumps(main), encoding="utf-8")
    assert_true(payload_path(resource, "mcp_reaper_json.lua").is_file())
    assert_true(not startup_path(resource).exists())


def test_source_identity_and_old_binary_fail_closed(scratch):
    package, bridge, archive, target = make_worker_package(scratch)
    executable = package / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    identity_bytes = executable.read_bytes()
    identity = packaging.extract_build_identity(identity_bytes)
    assert_equal(identity["source"]["kind"], "git-worktree-sha256-v2")
    for malformed in (
        identity_bytes + packaging.BUILD_IDENTITY_MARKER + b'{"schema_version":1}\n',
        identity_bytes.replace(b"git-worktree-sha256-v2", b"git", 1),
        identity_bytes[:identity_bytes.index(packaging.BUILD_IDENTITY_MARKER)
                       + len(packaging.BUILD_IDENTITY_MARKER)],
    ):
        try:
            packaging.extract_build_identity(malformed)
        except packaging.PackageError:
            pass
        else:
            raise AssertionError("malformed/duplicate/truncated build identity was accepted")
        try:
            installer.extract_build_identity(malformed)
        except installer.Conflict:
            pass
        else:
            raise AssertionError("installer accepted malformed build identity")
    try:
        packaging.write_worker_manifest(
            package / "wrong-base.json", executable, target=target, version=VERSION,
            source_commit_value="c" * 40)
    except packaging.PackageError as error:
        assert_true("base commit" in str(error), error)
    else:
        raise AssertionError("packaging accepted a caller base commit that differs from the binary")
    try:
        packaging.write_worker_manifest(
            package / "wrong-source.json", executable, target=target, version=VERSION,
            source_commit_value=COMMIT, expected_source_sha256="c" * 64)
    except packaging.PackageError as error:
        assert_true("source identity" in str(error), error)
    else:
        raise AssertionError("packaging accepted a mismatched expected source identity")
    # Tampering the claimed source identity must not match the embedded identity.
    manifest = read_json(package / "artifact-worker.json")
    manifest["build"]["source"]["sha256"] = "c" * 64
    (package / "artifact-worker.json").write_text(json.dumps(manifest), encoding="utf-8")
    resource = scratch / "resource"
    resource.mkdir()
    report = installer.install(resource, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    assert_true("source identity" in report["companion"]["reason"].lower())
    resource2 = scratch / "resource2"
    resource2.mkdir()
    assert_conflict(installer.install, resource2, bridge, version=VERSION, companion="auto")
    assert_true(not (Path(resource2) / "Scripts/mcp-reaper/bin").exists())

    # Legacy binary without the embedded marker is never executable/installable.
    legacy = scratch / "legacy-package"
    legacy_bridge = write_fixture_bridge(legacy / "bridge")
    executable = legacy / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    body = fake_binary(target).split(packaging.BUILD_IDENTITY_MARKER)[0]
    executable.write_bytes(body)
    digest = packaging.sha256_bytes(body)
    manifest = {
        "schema_version": 1,
        "kind": packaging.WORKER_MANIFEST_KIND,
        "worker_protocol": 1,
        "bridge_version": VERSION,
        "target": target,
        "path": executable.name,
        "bytes": len(body),
        "sha256": digest,
        "build": {
            "version": VERSION,
            "source_commit": COMMIT,
            "target": target,
            "source": {"kind": packaging.BUILD_IDENTITY_KIND, "sha256": "b" * 64,
                       "base_commit": COMMIT, "dirty": False},
        },
        "owner": {"kind": "package-archive", "name": "mcp-reaper"},
    }
    (legacy / "artifact-worker.json").write_text(json.dumps(manifest), encoding="utf-8")
    try:
        packaging.write_worker_manifest(
            legacy / "other.json", executable, target=target, version=VERSION,
            source_commit_value=COMMIT)
    except packaging.PackageError as error:
        assert_true("embedded" in str(error), error)
    else:
        raise AssertionError("packaging created a worker manifest for a legacy binary")
    resource3 = scratch / "resource3"
    resource3.mkdir()
    report = installer.install(resource3, legacy_bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    assert_true("embedded build identity" in report["companion"]["reason"])
    resource4 = scratch / "resource4"
    resource4.mkdir()
    assert_conflict(
        installer.install, resource4, legacy_bridge, version=VERSION, companion="auto")
    assert_true(not (Path(resource4) / "Scripts/mcp-reaper/bin").exists())

    # Owner kind is bound to location: archive manifests cannot claim install owner.
    (package / "artifact-worker.json").write_text(
        json.dumps(read_json(package / "artifact-worker.json")), encoding="utf-8")
    archive_manifest = read_json(package / "artifact-worker.json")
    archive_manifest["build"]["source"]["sha256"] = "b" * 64
    archive_manifest["owner"] = {"kind": "mcp-reaper-install", "install_id": "x",
                                 "resource_identity": "a" * 64}
    (package / "artifact-worker.json").write_text(json.dumps(archive_manifest), encoding="utf-8")
    resource5 = scratch / "resource5"
    resource5.mkdir()
    report = installer.install(resource5, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    assert_true("owner" in report["companion"]["reason"])

    # Installed-layout manifest with archive owner is the reverse substitution.
    installed = scratch / "installed-source"
    installed.mkdir()
    for path in bridge.glob("*.lua"):
        shutil.copyfile(path, installed / path.name)
    (installed / "bin").mkdir()
    installed_binary = installed / "bin" / executable.name
    installed_binary.write_bytes(fake_binary(target))
    packaging.write_worker_manifest(
        installed / "artifact-worker.json", installed_binary, target=target,
        version=VERSION, source_commit_value=COMMIT,
        owner={"kind": "package-archive", "name": "mcp-reaper"},
    )
    resource6 = scratch / "resource6"
    resource6.mkdir()
    assert_conflict(
        installer.install, resource6, installed, version=VERSION,
        companion=installed_binary,
        companion_manifest=installed / "artifact-worker.json",
    )


def test_provision_rejects_mutated_or_outside_bridge_source(scratch):
    source_root, bridge, executable, target, source_digest = make_provision_source(scratch)
    (bridge / "mcp_reaper_json.lua").write_text("-- mutated copy\n", encoding="utf-8")
    resource = scratch / "resource"
    resource.mkdir()
    try:
        installer.provision_private_worker(
            resource, bridge, executable, target=target, version=VERSION,
            source_commit_value=None, source_root=source_root)
    except installer.Conflict as error:
        assert_true("source" in str(error).lower(), error)
    else:
        raise AssertionError("mutated bridge source was provisioned")
    assert_true(not payload_path(resource, "mcp_reaper_json.lua").exists())

    source_root2, bridge2, executable2, target2, source_digest2 = make_provision_source(
        scratch / "second")
    outsider = scratch / "outside-bridge"
    shutil.copytree(bridge2, outsider)
    resource2 = scratch / "resource2"
    resource2.mkdir()
    assert_conflict(
        installer.provision_private_worker, resource2, outsider, executable2,
        target=target2, version=VERSION, source_commit_value=None,
        source_root=source_root2,
    )
    assert_true(not payload_path(resource2, "mcp_reaper_json.lua").exists())


def test_provision_rejects_untrusted_source_map(scratch):
    source_root, bridge, executable, target, source_digest = make_provision_source(scratch)
    archived = scratch / "archived" / "bridge"
    shutil.copytree(bridge, archived)
    files = []
    for path in sorted(archived.glob("*.lua")):
        metadata = path.stat()
        files.append({"path": path.name, "sha256": packaging.sha256_file(path),
                      "bytes": metadata.st_size, "mode": stat.S_IMODE(metadata.st_mode)})
    map_path = scratch / "archived" / "source-map.json"
    map_path.write_text(json.dumps({
        "schema_version": 1,
        "kind": "mcp-reaper-verified-source-map",
        "source": {**packaging.extract_build_identity(executable.read_bytes())["source"]},
        "files": files,
    }), encoding="utf-8")
    resource = scratch / "resource"
    resource.mkdir()
    try:
        installer.provision_private_worker(
            resource, archived, executable, target=target, version=VERSION,
            source_commit_value=None, source_manifest=map_path)
    except installer.Conflict as error:
        assert_true("trust anchor" in str(error) or "source root" in str(error), error)
    else:
        raise AssertionError("caller-supplied source map was trusted")
    assert_true(not payload_path(resource, "mcp_reaper_json.lua").exists())


def test_provision_rejects_excluded_root_bridge_and_ignored_lua(scratch):
    source_root, bridge, executable, target, source_digest = make_provision_source(scratch)
    excluded_bridge = source_root / "target" / "bridge"
    shutil.copytree(bridge, excluded_bridge)
    resource = scratch / "resource"
    resource.mkdir()
    assert_conflict(
        installer.provision_private_worker, resource, excluded_bridge, executable,
        target=target, version=VERSION, source_commit_value=None,
        source_root=source_root,
    )
    assert_true(not payload_path(resource, "mcp_reaper_json.lua").exists())

    ignored_root = scratch / "ignored-source"
    ignored_root.mkdir()
    ignored_bridge = write_fixture_bridge(ignored_root / "bridge")
    (ignored_root / ".gitignore").write_text("bridge/ignored.lua\n", encoding="utf-8")
    (ignored_bridge / "ignored.lua").write_text("-- ignored but copied\n", encoding="utf-8")
    for command in (["git", "init", "-q"], ["git", "config", "user.name", "fixture"],
                    ["git", "config", "user.email", "fixture@example.invalid"],
                    ["git", "add", "-A"]):
        subprocess.run(command, cwd=ignored_root, check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ignored_digest = provenance.canonical_source_digest(ignored_root)
    ignored_binary = scratch / "ignored-binary" / Path(executable).name
    ignored_binary.parent.mkdir()
    ignored_binary.write_bytes(fake_binary(target, source_sha256=ignored_digest,
                                           base_commit=None, dirty=True))
    resource2 = scratch / "resource2"
    resource2.mkdir()
    try:
        installer.provision_private_worker(
            resource2, ignored_bridge, ignored_binary, target=target, version=VERSION,
            source_commit_value=None, source_root=ignored_root)
    except installer.Conflict as error:
        assert_true("canonical source set" in str(error), error)
    else:
        raise AssertionError("ignored Lua inside the bridge directory was provisioned")
    assert_true(not payload_path(resource2, "ignored.lua").exists())


def test_build_identity_null_base_commit_is_supported(scratch):
    source_root, bridge, executable, target, source_digest = make_provision_source(scratch)
    manifest = packaging.write_worker_manifest(
        executable.parent / "artifact-worker.json", executable, target=target,
        version=VERSION, source_commit_value=None)
    assert_equal(manifest["build"]["source"]["base_commit"], None)
    assert_equal(manifest["build"]["source_commit"], None)
    resource = scratch / "resource"
    resource.mkdir()
    report = installer.provision_private_worker(
        resource, bridge, executable, target=target, version=VERSION,
        source_commit_value=None, source_root=source_root)
    receipt = read_json(Path(resource) / ".mcp-reaper/artifact-worker-receipt.json")
    assert_equal(receipt["build"]["source"]["base_commit"], None)
    assert_equal(receipt["build"]["source_commit"], None)
    assert_equal(receipt["build"]["source"]["sha256"], source_digest)
    installer.validate_worker_against_main(resource)
    assert_equal(report["target"], target)


def test_worker_manifest_digest_architecture_and_option_are_enforced(scratch):
    package, bridge, archive, target = make_worker_package(scratch)
    executable = package / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
    original = executable.read_bytes()
    executable.write_bytes(original + b"tamper")
    resource = scratch / "resource"
    resource.mkdir()
    report = installer.install(resource, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    assert_true(not (Path(resource) / "Scripts/mcp-reaper/bin").exists())
    assert_true(payload_path(resource, "mcp_reaper_json.lua").is_file())

    resource2 = scratch / "resource2"
    resource2.mkdir()
    assert_conflict(installer.install, resource2, bridge, version=VERSION, companion="auto")
    assert_true(not payload_path(resource2, "mcp_reaper_json.lua").exists())
    executable.write_bytes(original)

    other = "aarch64-unknown-linux-gnu" if target != "aarch64-unknown-linux-gnu" else "x86_64-unknown-linux-gnu"
    manifest = read_json(package / "artifact-worker.json")
    manifest["target"] = other
    (package / "artifact-worker.json").write_text(json.dumps(manifest), encoding="utf-8")
    resource3 = scratch / "resource3"
    resource3.mkdir()
    report = installer.install(resource3, bridge, version=VERSION)
    assert_equal(report["companion"]["state"], "blocked")
    assert_true(not (Path(resource3) / "Scripts/mcp-reaper/bin").exists())


def test_managed_worker_upgrade_and_uninstall_ownership(scratch):
    package, bridge, archive, target = make_worker_package(scratch)
    resource = scratch / "resource"
    resource.mkdir()
    installer.install(resource, bridge, version=VERSION, companion="auto")
    binary = Path(resource) / "Scripts/mcp-reaper/bin" / Path(package / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")).name
    modified = binary.read_bytes() + b"local modification"
    binary.write_bytes(modified)
    report = installer.uninstall(resource)
    assert_equal(report["companion"]["state"], "removed_modified_preserved")
    assert_equal(binary.read_bytes(), modified)
    assert_true(not (Path(resource) / "Scripts/mcp-reaper/artifact-worker.json").exists())

    resource2 = scratch / "resource2"
    resource2.mkdir()
    installer.install(resource2, bridge, version=VERSION, companion="auto")
    report = installer.install(resource2, bridge, version="0.1.6", companion=None)
    assert_equal(report["companion"]["state"], "retired_stale")
    assert_true(not (Path(resource2) / "Scripts/mcp-reaper/bin").exists())
    assert_true(not (Path(resource2) / "Scripts/mcp-reaper/artifact-worker.json").exists())


def installer_cli(action, resource, bridge=None, *, extra=(), code=0, interrupt=None):
    command = [sys.executable, str(ROOT / "scripts/install-bridge.py"), action,
               "--resource-dir", str(resource)]
    if bridge is not None:
        command.extend(["--payload", str(bridge)])
    command.extend(extra)
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if interrupt is not None:
        environment.update(
            PYTHONPATH=str(ROOT / "tests/fixtures/install-adversarial/interrupt"),
            TEST_INSTALL_INTERRUPT=interrupt,
        )
    run = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=30)
    assert_equal(run.returncode, code, f"{command}: {run.stdout}\n{run.stderr}")
    return None if interrupt else json.loads(run.stdout)


def resource_snapshot(resource):
    return {
        path.relative_to(resource).as_posix(): (
            stat.S_IMODE(path.lstat().st_mode),
            os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None,
        )
        for path in resource.rglob("*")
    }


def archive_pairs(scratch):
    target = installer._host_target()
    packages = []
    for label in ("original", "replacement"):
        root = scratch / label
        bridge = root / "bridge"
        shutil.copytree(packages[0][0] if packages else ROOT / "bridge", bridge)
        if label == "replacement":
            with (bridge / "mcp_reaper_json.lua").open("ab") as module:
                module.write(b"\n-- genuine same-version source change\n")
        version = re.search(
            r'bridge_version\s*=\s*"([^"]+)"',
            (bridge / "mcp_reaper_runtime_store.lua").read_text(encoding="utf-8")).group(1)
        _, _, digest = installer._load_payload(bridge, version=version)
        binary = root / ("mcp-reaper.exe" if "windows" in target else "mcp-reaper")
        binary_data = fake_binary(
            target, version=version, source_sha256=provenance.canonical_source_digest(root),
            base_commit=None, dirty=True, bridge_digest=digest)
        binary.write_bytes(binary_data)
        packaging.write_worker_manifest(
            root / "artifact-worker.json", binary, target=target, version=version)
        packages.append((bridge, binary_data))
    return packages


def lua_worker_status(resource, bridge, *, fallback=False):
    lua, _ = find_lua()
    if not lua:
        raise BlockedPrerequisite("installed worker verification requires a native Lua interpreter")
    fixture = ROOT / "tests/fixtures/native-provisioning/worker_status.lua"
    module_dir = (resource / "Scripts/mcp-reaper").resolve()
    action = "fallback" if fallback else "preloaded"
    with tempfile.TemporaryDirectory(prefix="mcp-worker-inspect-") as directory:
        run = subprocess.run(
            [lua, str(fixture), str(bridge.resolve()), str(module_dir), str(resource.resolve()), action],
            capture_output=True, encoding="utf-8", timeout=30,
            env={**os.environ, "NATIVE_PROVISIONING_STATUS_DIR": directory,
                 "NATIVE_PROVISIONING_FAKE_OS": "macOS-arm64" if sys.platform == "darwin"
                 else "Windows" if os.name == "nt" else "Linux"},
        )
    assert_equal(run.returncode, 0, run.stderr)
    return json.loads(run.stdout)


def assert_generation(resource, bridge, binary_data):
    bound = installer.validate_worker_against_main(resource)
    main, worker = bound["main"], bound["worker"]
    assert_equal(main["source"]["executable_sha256"], installer.sha256_bytes(binary_data))
    assert_equal((resource / worker["executable_path"]).read_bytes(), binary_data)
    manifest = read_json(resource / worker["manifest_path"])
    assert_equal(manifest["bridge_manifest_sha256"], main["manifest_sha256"])
    for record in main["owned_files"]:
        assert_equal((resource / record["path"]).read_bytes(), (bridge / Path(record["path"]).name).read_bytes())
    status = lua_worker_status(resource, bridge)
    assert_equal(status["available"], True, status)
    assert_equal(Path(status["path"]).resolve(), (resource / worker["executable_path"]).resolve())
    return bound


def test_windows_companion_rejects_writable_private_state(scratch):
    (bridge, binary_data), _ = archive_pairs(scratch)
    resource = scratch / "resource"
    resource.mkdir()
    installer_cli("install", resource, bridge, extra=("--companion", "--require-companion"))
    verified = installer.validate_worker_against_main(resource)
    assert_equal(verified["worker"]["executable_sha256"], installer.sha256_bytes(binary_data))
    private = resource / ".mcp-reaper"
    unrelated = private / "keep.txt"
    unrelated.write_bytes(b"unrelated private state")

    def acl(path, *args):
        run = subprocess.run(["icacls.exe", str(path), *args], capture_output=True, check=True)
        return run.stdout

    for path in (resource / installer.MAIN_RECEIPT, private):
        acl(path, "/grant", "*S-1-1-0:(W)")
        try:
            original = resource_snapshot(resource)
            descriptors = [acl(entry) for entry in (path, unrelated)]
            for mode in ((), ("--dry-run",)):
                refusal = installer_cli("install", resource, bridge,
                                        extra=("--require-companion", *mode), code=1)
                assert_true("untrusted principal" in refusal["reason"], refusal)
            assert_equal(resource_snapshot(resource), original)
            assert_equal([acl(entry) for entry in (path, unrelated)], descriptors)
        finally:
            acl(path, "/remove:g", "*S-1-1-0")
    assert_equal(installer_cli("install", resource, bridge,
                               extra=("--require-companion",))["companion"]["state"],
                 "existing_verified")


def test_windows_install_pins_changed_destination_parent(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch)
    parent = resource / "Scripts/mcp-reaper"
    parent.mkdir(parents=True)
    outside = scratch / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_bytes(b"outside resource")
    original_replace = installer._atomic_replace
    attempted = []

    def assert_parent_pinned(source, destination, **kwargs):
        if destination.parent == parent:
            attempted.append(destination.name)
            moved = outside / "renamed"
            command = [sys.executable, "-c",
                       "import os,sys; os.rename(sys.argv[1], sys.argv[2])", str(parent), str(moved)]
            run = subprocess.run(command, capture_output=True, text=True, timeout=10)
            assert_true(run.returncode != 0 and "[WinError 32]" in run.stderr, run.stderr)
            assert_true(not moved.exists())
        return original_replace(source, destination, **kwargs)

    installer._atomic_replace = assert_parent_pinned
    try:
        installer.install(resource, payload, version=VERSION)
    finally:
        installer._atomic_replace = original_replace
    assert_true(attempted)
    assert_equal(sentinel.read_bytes(), b"outside resource")
    assert_equal(list(outside.iterdir()), [sentinel])

    # A parent swapped after transaction preflight but before the pin is
    # acquired must be rejected before the first destination is changed.
    replacement = bridge_payload(scratch, version="update")
    (replacement / "mcp_reaper_bridge.lua").write_bytes(b"return 'changed'\n")
    parked = resource / "Scripts/parked"
    original_replay = installer._replay

    def replay_after_swap(*args):
        parent.rename(parked)
        parent.symlink_to(outside, target_is_directory=True)
        try:
            return original_replay(*args)
        finally:
            parent.rmdir()
            parked.rename(parent)

    installer._replay = replay_after_swap
    try:
        assert_conflict(installer.install, resource, replacement, version=VERSION)
    finally:
        installer._replay = original_replay
    assert_equal(list(outside.iterdir()), [sentinel])
    assert_equal(sentinel.read_bytes(), b"outside resource")
    installer.recover(resource)
    assert_equal(payload_path(resource, "mcp_reaper_bridge.lua").read_bytes(), b"return 'changed'\n")


def test_windows_replay_refuses_replaced_companion_parent(scratch):
    (bridge, _), _ = archive_pairs(scratch)
    resource = scratch / "resource"
    parent = resource / installer.WORKER_BIN_DIR
    parent.mkdir(parents=True)
    original = parent.with_name("original-bin")
    before_replay = installer._replay

    def replay_after_replacement(*args):
        parent.rename(original)
        parent.mkdir()
        subprocess.run(["icacls.exe", str(parent), "/grant", "*S-1-1-0:(OI)(CI)(W)"],
                       capture_output=True, check=True)
        return before_replay(*args)

    with mock.patch.object(installer, "_replay", replay_after_replacement):
        assert_conflict(installer.install, resource, bridge, companion="auto", require_companion=True)
    assert_conflict(installer.recover, resource)
    assert_equal(list(parent.iterdir()), [])
    for relative in (installer.MAIN_RECEIPT, installer.WORKER_RECEIPT, installer.WORKER_MANIFEST_RELATIVE):
        assert_true(not (resource / relative).exists(), relative)
    assert_true(not payload_path(resource, "mcp_reaper_bridge.lua").exists())
    parent.rmdir()
    original.rename(parent)
    assert_equal(installer.recover(resource)["outcomes"][0]["state"], "recovered")


def test_require_companion_blocks_without_executable_perl(scratch):
    (bridge, _), _ = archive_pairs(scratch)
    verifier = scratch / "perl"
    for existing in (False, True):
        resource = scratch / f"resource-{existing}"
        resource.mkdir()
        if existing:
            installer.install(resource, bridge, companion="auto")
        original = resource_snapshot(resource)
        for dry_run in (True, False):
            with mock.patch.object(installer, "POSIX_WORKER_VERIFIER", verifier):
                try:
                    installer.install(resource, bridge, companion=None if existing else "auto",
                                      require_companion=True, dry_run=dry_run)
                except installer.MissingPrerequisite as error:
                    assert_true("/usr/bin/perl" in str(error), error)
                else:
                    raise AssertionError("required companion was accepted without executable Perl")
            assert_equal(resource_snapshot(resource), original)
        verifier.write_bytes(b"not executable")
        verifier.chmod(0o600)


def test_provisioning_prerequisite_classification(scratch):
    lua, _ = find_lua()
    if lua is None:
        raise BlockedPrerequisite("configured Lua regression requires a local Lua >= 5.3 executable")
    lua = str(Path(lua).resolve())
    script = ROOT / "scripts/test-native-provisioning.py"
    native = load_module("test_native_provisioning_prerequisites", script)
    with mock.patch.dict(os.environ, {"PATH": "", "MCP_REAPER_LUA": lua, "LUA": ""}):
        for resolve in (find_lua, native.find_lua):
            selected, version = resolve()
            assert_equal(Path(selected).resolve() if selected else None, Path(lua))
            assert_true(version)
        target = installer._host_target()
        binary = scratch / ("worker.exe" if os.name == "nt" else "worker")
        for data, code, status, diagnostic in (
                (b"no embedded marker", 2, "blocked", "identity is absent"),
                (installer.BUILD_IDENTITY_MARKER + b"{not-json}\n", 1, "failed", "malformed build identity"),
                (fake_binary(target, version="0.0.1"), 2, "blocked", "version or target does not match")):
            binary.write_bytes(data)
            run = subprocess.run(
                [sys.executable, str(script)],
                env={**os.environ, "MCP_REAPER_STATIC_BINARY": str(binary)},
                capture_output=True, encoding="utf-8", timeout=30,
            )
            assert_equal(run.returncode, code, (run.stdout, run.stderr))
            assert_equal(json.loads(run.stdout)["status"], status)
            assert_true(diagnostic in run.stdout, run.stdout)


def test_cli_same_version_companion_binding(scratch):
    (original, old_binary), (matched, new_binary) = archive_pairs(scratch)
    stale = scratch / "stale"
    shutil.copytree(original.parent, stale)
    shutil.copyfile(matched / "mcp_reaper_json.lua", stale / "bridge/mcp_reaper_json.lua")
    # Even a rewritten archive manifest is not proof of a different module set.
    stale_manifest = stale / "artifact-worker.json"
    claimed = read_json(stale_manifest)
    version = claimed["bridge_version"]
    claimed["bridge_manifest_sha256"] = installer._load_payload(matched, version=version)[2]
    stale_manifest.write_text(json.dumps(claimed), encoding="utf-8")
    fresh = scratch / "fresh"
    fresh.mkdir()
    assert_equal(installer_cli(
        "install", fresh, original, extra=("--require-companion",), code=2)["blocked"], True)
    assert_equal(resource_snapshot(fresh), {})
    assert_true("complete bridge manifest" in installer_cli(
        "install", fresh, stale / "bridge", extra=("--companion",), code=1)["reason"])
    assert_equal(resource_snapshot(fresh), {})

    required = ("--require-companion",)
    for action in ("install", "upgrade"):
        resource = scratch / action
        resource.mkdir()
        selected = ("--companion", "--startup", "--install-id", "fixture:mcp-reaper", *required)
        installer_cli("install", resource, original, extra=selected)
        before = assert_generation(resource, original, old_binary)
        repeat = installer_cli(action, resource, original, extra=required)
        assert_equal(repeat["companion"]["state"], "existing_verified")
        if os.name != "nt":
            # POSIX mode bits can make the retained executable unreadable as a
            # private file.  Windows has no equivalent mode transition.
            executable = resource / before["worker"]["executable_path"]
            executable.chmod(0o600)
            unusable = resource_snapshot(resource)
            installer_cli(action, resource, original, extra=required, code=2)
            assert_equal(resource_snapshot(resource), unusable, "require-companion changed an unavailable pair")
        repeat = installer_cli(action, resource, original, extra=("--companion", *required))
        assert_equal(repeat["companion"]["state"], "installed")
        assert_equal(assert_generation(resource, original, old_binary)["worker"], before["worker"])

        preimage = resource_snapshot(resource)
        installer_cli(action, resource, stale / "bridge", extra=("--companion",), code=1)
        if required:
            installer_cli(action, resource, matched, extra=required, code=2)
        assert_equal(resource_snapshot(resource), preimage, "stale or absent pair changed the old generation")

        replacement = scratch / f"{action}-replacement"
        replacement.mkdir()
        installer_cli("install", replacement, original, extra=selected)
        installer_cli(action, replacement, matched, extra=("--companion", *required))
        verified = assert_generation(replacement, matched, new_binary)
        assert_true(verified["main"]["manifest_sha256"] != before["main"]["manifest_sha256"])
        assert_true(verified["worker"]["build"]["source"]["sha256"] != before["worker"]["build"]["source"]["sha256"])

        installer_cli(action, resource, stale / "bridge")
        status = installer_cli("status", resource)
        assert_equal(status["installed"], True)
        assert_true("source" not in status["receipt"], status)
        assert_equal(status["artifact_worker"], None)
        assert_true(not (resource / before["worker"]["executable_path"]).exists())
        assert_true(not (resource / before["worker"]["manifest_path"]).exists())
        assert_equal(payload_path(resource).read_bytes(), (matched / "mcp_reaper_json.lua").read_bytes())
        lua = lua_worker_status(resource, matched, fallback=True)
        assert_equal(lua["available"], False, lua)
        assert_equal(lua["legacy_fallback"], True, lua)


def test_cli_companion_conflict_preflights_every_destination(scratch):
    (original, _), (matched, _) = archive_pairs(scratch)
    resource = scratch / "resource"
    resource.mkdir()
    installer_cli("install", resource, original)
    relative = installer._worker_binary_relative(installer._host_target())
    unowned = resource / relative
    unowned.parent.mkdir()
    unowned.write_bytes(b"locally managed companion\n")
    before = resource_snapshot(resource)
    for preview in ((), ("--dry-run",)):
        refusal = installer_cli("upgrade", resource, matched, extra=("--companion", "--startup", *preview), code=1)
        assert_true("unowned" in refusal["reason"], refusal)
        assert_equal(resource_snapshot(resource), before, "companion preflight changed Lua, startup or receipt")
    unowned.unlink()
    before = resource_snapshot(resource)
    with installer.ResourceLock(resource):
        preview = installer_cli("upgrade", resource, matched, extra=("--companion", "--startup", "--dry-run"))
        assert_equal(preview["companion"]["state"], "would_install", preview)
    assert_equal(resource_snapshot(resource), before, "preview wrote state while another operation held the lock")
    installer_cli("upgrade", resource, matched, extra=("--companion", "--startup"))
    startup_path(resource).write_bytes(startup_path(resource).read_bytes().replace(
        b"Generated by scripts/install-bridge.py", b"Locally edited startup integration"))
    before = resource_snapshot(resource)
    installer_cli("uninstall", resource, code=1)
    assert_equal(resource_snapshot(resource), before, "failed uninstall changed the companion or receipts")


def test_cli_companion_transaction_boundaries(scratch):
    (original, old_binary), (matched, new_binary) = archive_pairs(scratch)
    worker = Path(installer._worker_binary_relative(installer._host_target())).name
    main = "install-receipt.json"
    companion = "artifact-worker-receipt.json"
    manifest = "artifact-worker.json"
    install_boundaries = [f"before_replace:{worker}:1"] + [
        f"after_replace:{name}:1" for name in (worker, manifest, companion, "__startup.lua", main)]
    upgrade_boundaries = [f"before_replace:{main}:1", f"after_replace:{main}:1",
                          *install_boundaries[:-1], f"after_replace:{main}:2"]
    uninstall_boundaries = [f"before_replace:{main}:1", f"after_replace:{main}:1"] + [
        f"after_unlink:{name}:1" for name in ("__startup.lua", worker, manifest, companion, main)]
    for action, boundaries in (("install", install_boundaries), ("upgrade", upgrade_boundaries),
                               ("uninstall", uninstall_boundaries)):
        for index, boundary in enumerate(boundaries):
            resource = scratch / f"{action}-{index}"
            resource.mkdir()
            if action != "install":
                installer_cli("install", resource, original, extra=(
                    "--companion", "--install-id", "fixture:atomic",
                    "--startup" if action == "uninstall" else "--no-startup",
                ))
            payload = matched if action != "uninstall" else None
            opts = ("--companion", "--startup") if payload is not None else ()
            installer_cli(action, resource, payload, extra=opts, code=86, interrupt=boundary)
            state = installer_cli("status", resource)
            assert_equal(state["pending_transactions"], 1, (action, boundary, state))
            authoritative_main = state["receipt"]
            if authoritative_main is not None and "source" in authoritative_main:
                expected_binary = old_binary if boundary == f"before_replace:{main}:1" else new_binary
                binding = installer.validate_worker_against_main(resource)
                assert_equal((resource / binding["worker"]["executable_path"]).read_bytes(), expected_binary)
            else:
                lua = lua_worker_status(resource, original if action == "uninstall" else matched)
                assert_equal(lua["available"], False, (action, boundary, lua))
            assert_equal(len(installer_cli("recover", resource)["outcomes"]), 1, boundary)
            assert_equal(installer_cli("recover", resource)["outcomes"], [], boundary)
            state = installer_cli("status", resource)
            assert_equal(state["pending_transactions"], 0, state)
            if payload is not None:
                assert_generation(resource, matched, new_binary)
                installer_cli(action, resource, payload, extra=opts)
                assert_generation(resource, matched, new_binary)
            else:
                assert_equal(state["installed"], False, state)
                assert_equal(state["artifact_worker"], None, state)
                assert_true(not (resource / "Scripts/mcp-reaper").exists(), boundary)
                assert_true(not startup_path(resource).exists(), boundary)
                assert_equal(installer_cli("uninstall", resource, code=1)["reason"], "not_installed")


def test_package_rebuild_removes_only_exact_target_sidecars(scratch):
    output = scratch / "dist"
    output.mkdir()
    target = "x86_64-unknown-linux-gnu"
    name = f"mcp-reaper-{target}"
    archive = output / f"{name}.tar.gz"
    archive.write_bytes(b"archive")
    owned = [
        output / f"{archive.name}.sig",
        output / f"{archive.name}.minisig",
        output / f"{archive.name}.sha256",
        output / f"{archive.name}.signature-failure.log",
        output / f"{archive.name}.openssl.verify-failure",
        output / f"{archive.name}.minisign.verify-failure",
        output / f"{name}.signing.json",
        output / f"{name}.macos-signing.json",
    ]
    unrelated = output / "mcp-reaper-other-target.tar.gz.sig"
    for path in owned + [unrelated]:
        path.write_bytes(b"stale")
    environment = {**os.environ, "MCP_REAPER_OUTPUT_DIR": str(output),
                   "MCP_REAPER_CLEAN_SIDECARS_ONLY": "1"}
    bash = find_posix_bash()
    if bash is None:
        raise BlockedPrerequisite("package.sh sidecar cleanup requires a usable local POSIX Bash "
                                  "(Git Bash, MSYS or Cygwin on Windows)")
    result = subprocess.run(
        [bash, "scripts/package.sh", target], cwd=ROOT,
        env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert_equal(result.returncode, 0, result.stderr)
    for path in owned:
        assert_true(not path.exists(), f"stale exact sidecar survived: {path.name}")
    assert_true(archive.is_file(), "cleanup removed the archive itself")
    assert_true(unrelated.is_file(), "cleanup removed an unrelated target sidecar")


def test_duplicate_content_staging_is_per_destination(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload_v1 = bridge_payload(scratch, version="duplicate-v1", modules={
        "mcp_reaper_bridge.lua": "return {version = 1}\n",
        "mcp_reaper_json.lua": "return {one = true}\n",
        "mcp_reaper_extra.lua": "return {two = true}\n",
    })
    installer.install(resource, payload_v1, version="0.1.4")
    payload_v2 = bridge_payload(scratch, version="duplicate-v2", modules={
        "mcp_reaper_bridge.lua": "return {version = 2}\n",
        "mcp_reaper_json.lua": "return {same = true}\n",
        "mcp_reaper_extra.lua": "return {same = true}\n",
    })
    original_replace = installer._atomic_replace

    def fail_on_second_duplicate(source, destination, **kwargs):
        destination = Path(destination)
        if destination.parent.name == "mcp-reaper" and destination.name == "mcp_reaper_json.lua":
            raise RuntimeError("simulated interruption after the identical-content sibling")
        return original_replace(source, destination, **kwargs)

    installer._atomic_replace = fail_on_second_duplicate
    try:
        try:
            installer.install(resource, payload_v2, version=VERSION)
        except RuntimeError:
            pass
        else:
            raise AssertionError("simulated duplicate-content interruption did not abort")
    finally:
        installer._atomic_replace = original_replace
    journals = list((Path(resource) / ".mcp-reaper/transactions").glob("*/transaction.json"))
    assert_equal(len(journals), 1)
    report = installer.install(resource, payload_v2, version=VERSION)
    assert_true(report["ok"])
    assert_equal(payload_path(resource, "mcp_reaper_json.lua").read_bytes(),
                 (payload_v2 / "mcp_reaper_json.lua").read_bytes())
    assert_equal(payload_path(resource, "mcp_reaper_extra.lua").read_bytes(),
                 (payload_v2 / "mcp_reaper_extra.lua").read_bytes())


def test_shebang_only_startup_without_newline_conflicts(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    startup_path(resource).parent.mkdir(parents=True)
    shebang = b"#!/usr/bin/env lua"
    startup_path(resource).write_bytes(shebang)
    payload = bridge_payload(scratch, version="shebang-only")
    assert_conflict(installer.install, resource, payload, version=VERSION, startup=True)
    assert_equal(startup_path(resource).read_bytes(), shebang)
    assert_true(not receipt_path(resource).exists())
    # Default startup-off installation leaves the file untouched.
    installer.install(resource, payload, version=VERSION)
    assert_equal(startup_path(resource).read_bytes(), shebang)
    assert_equal(read_json(receipt_path(resource))["startup"]["state"], "disabled")


def test_symlink_outside_profile_is_rejected(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    outside = scratch / "outside.lua"
    outside.write_text("-- outside\n", encoding="utf-8")
    destination = Path(resource) / "Scripts/mcp-reaper"
    destination.mkdir(parents=True)
    os.symlink(outside, destination / "mcp_reaper_json.lua")
    payload = bridge_payload(scratch, version="symlink")
    assert_conflict(installer.install, resource, payload, version=VERSION)
    assert_equal(outside.read_text(encoding="utf-8"), "-- outside\n")


def test_duplicate_and_edited_startup_markers_are_conflicts(scratch):
    payload = bridge_payload(scratch, version="markers")
    resource = scratch / "resource"
    resource.mkdir()
    startup_path(resource).parent.mkdir(parents=True)
    startup_path(resource).write_text(
        "-- mcp-reaper managed startup v1 BEGIN one\n"
        "-- mcp-reaper managed startup v1 END one\n"
        "-- mcp-reaper managed startup v1 BEGIN two\n"
        "-- mcp-reaper managed startup v1 END two\n",
        encoding="utf-8",
    )
    original = startup_path(resource).read_bytes()
    assert_conflict(installer.install, resource, payload, version=VERSION, startup=True)
    assert_equal(startup_path(resource).read_bytes(), original)
    assert_true(not (Path(resource) / "Scripts/mcp-reaper").exists())

    resource2 = scratch / "resource2"
    resource2.mkdir()
    installer.install(resource2, payload, version=VERSION, startup=True)
    edited = startup_path(resource2).read_text(encoding="utf-8").replace(
        "mcp-reaper startup:", "mcp-reaper startup-edited:")
    startup_path(resource2).write_bytes(edited.encode("utf-8"))
    assert_conflict(installer.install, resource2, payload, version=VERSION)
    assert_equal(startup_path(resource2).read_text(encoding="utf-8"), edited)


def test_stale_receipt_and_concurrent_lock(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="stale")
    installer.install(resource, payload, version=VERSION)
    receipt = read_json(receipt_path(resource))
    receipt["resource_identity"] = "b" * 64
    receipt_path(resource).write_text(json.dumps(receipt), encoding="utf-8")
    assert_conflict(installer.install, resource, payload, version=VERSION)

    resource2 = scratch / "resource2"
    resource2.mkdir()
    with installer.ResourceLock(resource2):
        run = subprocess.run(
            [sys.executable, str(ROOT / "scripts/install-bridge.py"), "install",
             "--resource-dir", str(resource2), "--payload", str(payload), "--version", VERSION],
            capture_output=True, text=True, timeout=30,
        )
        assert_equal(run.returncode, 1, run.stdout or run.stderr)
        assert_true("Another installer" in json.loads(run.stdout)["reason"], run.stdout)


def test_manifest_digest_and_omitted_module(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="manifest")
    manifest = manifest_for(payload)
    manifest_path = scratch / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    installer.install(resource, payload, manifest_path=manifest_path, version=VERSION)
    assert_true(receipt_path(resource).is_file())

    modified_payload = bridge_payload(scratch, version="manifest-modified")
    modified_manifest = manifest_for(modified_payload)
    manifest_path2 = scratch / "manifest2.json"
    manifest_path2.write_text(json.dumps(modified_manifest), encoding="utf-8")
    (modified_payload / "mcp_reaper_extra.lua").write_text("-- changed\n", encoding="utf-8")
    resource2 = scratch / "resource2"
    resource2.mkdir()
    assert_conflict(installer.install, resource2, modified_payload,
                    manifest_path=manifest_path2, version=VERSION)

    omitted_payload = bridge_payload(scratch, version="manifest-omitted")
    omitted_manifest = manifest_for(omitted_payload)
    omitted_manifest["bridge_files"] = [
        record for record in omitted_manifest["bridge_files"]
        if record["source"]["path"] != "mcp_reaper_extra.lua"
    ]
    omitted_path = scratch / "manifest3.json"
    omitted_path.write_text(json.dumps(omitted_manifest), encoding="utf-8")
    resource3 = scratch / "resource3"
    resource3.mkdir()
    assert_conflict(installer.install, resource3, omitted_payload,
                    manifest_path=omitted_path, version=VERSION)


def test_uninstall_handles_deleted_owned_file_and_status_is_read_only(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="deleted")
    installer.install(resource, payload, version=VERSION)
    payload_path(resource, "mcp_reaper_extra.lua").unlink()
    report = installer.uninstall(resource)
    assert_true(report["ok"])
    assert_true(not payload_path(resource, "mcp_reaper_bridge.lua").exists())
    assert_true(not receipt_path(resource).exists())

    fresh = scratch / "fresh"
    fresh.mkdir()
    state = installer.status(fresh)
    assert_true(not state["installed"])
    assert_true(not (fresh / ".mcp-reaper").exists(), "status wrote private state")


def test_installer_cli(scratch):
    resource = scratch / "resource"
    resource.mkdir()
    payload = bridge_payload(scratch, version="cli")
    command = [sys.executable, str(ROOT / "scripts/install-bridge.py"), "install",
               "--resource-dir", str(resource), "--payload", str(payload),
               "--version", VERSION, "--startup"]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert_equal(result.returncode, 0, result.stderr)
    report = json.loads(result.stdout)
    assert_equal(report["startup"]["state"], "inserted")
    status = subprocess.run(
        [sys.executable, str(ROOT / "scripts/install-bridge.py"), "status",
         "--resource-dir", str(resource)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert_equal(status.returncode, 0, status.stderr)
    assert_true(json.loads(status.stdout)["installed"])
    uninstall = subprocess.run(
        [sys.executable, str(ROOT / "scripts/install-bridge.py"), "uninstall",
         "--resource-dir", str(resource)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert_equal(uninstall.returncode, 0, uninstall.stderr)
    assert_true(not startup_path(resource).exists())


# --------------------------------------------------------------------------- #
# Optional native cold-start check (explicitly opt-in)
# --------------------------------------------------------------------------- #

def native_startup(reaper_exe, scratch):
    """Observe real autostart via the shared private-resource launcher.

    This intentionally does not pass an explicit startup script to REAPER.  The
    installer's ``Scripts/__startup.lua`` must be loaded by the host itself.
    """
    if not reaper_exe:
        print("blocked: REAPER_EXE is not set; native cold-start observation was not run.")
        return {"state": "blocked", "reason": "REAPER_EXE is not set."}
    resources = scratch / "native-resource"
    resources.mkdir(mode=0o700)
    payload = write_payload(scratch / "native-payload", {
        "mcp_reaper_bridge.lua": (
            'local path = assert(os.getenv("MCP_REAPER_TEST_MARKER"))\n'
            'local handle = assert(io.open(path, "a"))\n'
            'handle:write("run\\n")\n'
            'handle:close()\n'
            'return\n'
        ),
        "mcp_reaper_json.lua": "return {}\n",
    })
    installer.install(resources, payload, version=VERSION, startup=True)

    def launch(label):
        marker = scratch / f"startup-marker-{label}.log"
        environment = {**os.environ, "MCP_REAPER_TEST_MARKER": str(marker)}
        with common.launch_resource_host(
                reaper_exe, resources, env_extra=environment, startup_timeout=60) as host:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if marker.exists() and marker.read_text(encoding="utf-8").splitlines():
                    return
                if host.process.poll() is not None:
                    raise AssertionError(
                        f"disposable REAPER exited before running Scripts/__startup.lua ({label})")
                time.sleep(0.1)
            raise AssertionError(
                f"Scripts/__startup.lua did not run within 60s ({label}); "
                f"see {host.log} and {host.startup_log}")
        raise AssertionError("unreachable")

    launch("cold-1")
    launch("cold-2")
    installer.uninstall(resources)
    # Start once more after uninstall.  A fresh marker must stay absent.
    marker = scratch / "startup-marker-uninstalled.log"
    environment = {**os.environ, "MCP_REAPER_TEST_MARKER": str(marker)}
    with common.launch_resource_host(
            reaper_exe, resources, env_extra=environment, startup_timeout=60) as host:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if marker.exists():
                raise AssertionError("startup ran after uninstall")
            if host.process.poll() is not None:
                break
            time.sleep(0.1)
    return {"state": "verified", "launches": 2,
            "reason": "autostart ran once on two cold launches and stayed absent after uninstall."}


# --------------------------------------------------------------------------- #

OFFLINE_TESTS = (
    test_reapack_metadata_and_index,
    test_missing_indexer_is_blocked,
    test_wrong_indexer_version_is_blocked,
    test_incomplete_index_is_rejected,
    test_executed_indexer_failures_are_reported,
    test_missing_companion_is_blocked,
    test_worker_identity_can_be_blocked,
    test_public_mode_refuses_local_and_staging_commit_templates,
    test_public_mode_verifies_hosted_bytes,
    test_name_collisions_and_missing_references_are_rejected,
    test_reaperpkg_adapter,
    test_packaging_cli,
    test_fresh_install_defaults_startup_off,
    test_startup_opt_in_out_absent,
    test_startup_preserves_bom_crlf_and_custom_code,
    test_startup_preserves_mixed_newlines_and_early_return,
    test_startup_after_shebang,
    test_unsupported_startup_encoding_fails_closed,
    test_adopt_existing_manual_installation,
    test_upgrade_and_uninstall_only_unchanged_owned_files,
    test_upgrade_conflict_and_explicit_replace,
    test_interrupted_transaction_resumes,
    test_recovery_refuses_changed_preimage,
    test_worker_source_symlinks_and_parent_swaps_are_rejected,
    test_packaged_worker_manifest_and_optional_install,
    test_private_worker_provision_helper_and_receipt_binding,
    test_provision_rejects_mutated_or_outside_bridge_source,
    test_provision_rejects_untrusted_source_map,
    test_provision_rejects_excluded_root_bridge_and_ignored_lua,
    test_source_identity_and_old_binary_fail_closed,
    test_build_identity_null_base_commit_is_supported,
    test_worker_manifest_digest_architecture_and_option_are_enforced,
    test_managed_worker_upgrade_and_uninstall_ownership,
    test_cli_same_version_companion_binding,
    test_cli_companion_conflict_preflights_every_destination,
    test_cli_companion_transaction_boundaries,
    test_package_rebuild_removes_only_exact_target_sidecars,
    test_duplicate_content_staging_is_per_destination,
    test_shebang_only_startup_without_newline_conflicts,
    test_symlink_outside_profile_is_rejected,
    test_duplicate_and_edited_startup_markers_are_conflicts,
    test_stale_receipt_and_concurrent_lock,
    test_manifest_digest_and_omitted_module,
    test_uninstall_handles_deleted_owned_file_and_status_is_read_only,
    test_installer_cli,
    test_provisioning_prerequisite_classification,
)
if os.name == "nt":
    OFFLINE_TESTS += (test_windows_companion_rejects_writable_private_state,
                      test_windows_install_pins_changed_destination_parent,
                      test_windows_replay_refuses_replaced_companion_parent)
else:
    OFFLINE_TESTS += (test_require_companion_blocks_without_executable_perl,)


def run_offline():
    failures = []
    blocked = []
    for test in OFFLINE_TESTS:
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-package-") as temporary:
            scratch = Path(temporary)
            try:
                test(scratch)
            except BlockedPrerequisite as error:
                blocked.append((test.__name__, str(error)))
                print(f"BLOCKED {test.__name__}: {error}")
            except Exception:
                failures.append((test.__name__, traceback.format_exc()))
                print(f"FAIL {test.__name__}")
            else:
                print(f"ok   {test.__name__}")
    return failures, blocked


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-startup", action="store_true",
                        help="Run a disposable two-launch startup observation when REAPER_EXE is set.")
    parser.add_argument("--require-native", action="store_true",
                        help="Fail when the native host is unavailable.")
    arguments = parser.parse_args(argv)
    failures, blocked = run_offline()
    native = None
    if arguments.native_startup:
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-native-package-") as temporary:
            try:
                native = native_startup(os.environ.get("REAPER_EXE"), Path(temporary))
            except Exception:
                failures.append(("native_startup", traceback.format_exc()))
                print("FAIL native_startup")
            else:
                print(f"{native['state']} native_startup: {native['reason']}")
        if native and native["state"] == "blocked" and arguments.require_native:
            failures.append(("native_startup", native["reason"]))
    if failures:
        print(f"\n{len(failures)} failure(s)")
        for name, detail in failures:
            print(f"\n--- {name} ---\n{detail}")
        return 1
    print(f"\n{len(OFFLINE_TESTS) - len(blocked)} offline packaging/installer tests passed")
    return 2 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
