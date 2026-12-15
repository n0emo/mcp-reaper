#!/usr/bin/env python3
"""Offline exercise of the 6-target package, universal ReaperPkg, signing, and release workflow."""

import argparse
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from textwrap import dedent
import zipfile


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/packages.yml").read_text(encoding="utf-8")


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = load_script("release-verification")


def rejected(arguments, reason):
    with redirect_stderr(io.StringIO()) as stderr:
        status = ci.main(arguments)
    assert status == 1 and reason in stderr.getvalue(), (status, stderr.getvalue())


def workflow_step(name, *, checkout, env):
    step = re.search(
        rf"^      - name: {re.escape(name)}\n.*?^        run: \|\n((?:^          [^\n]*\n)+)",
        WORKFLOW, re.M | re.S,
    )
    assert step, name
    return subprocess.run([shutil.which("bash"), "-e", "-c", dedent(step[1])], cwd=checkout, env=env,
                          capture_output=True, text=True, timeout=60)


def record(path, value):
    ci.write_json(path, value)
    return path


def checksum(path):
    path.with_name(path.name + ".sha256").write_text(
        f"{ci.signing.sha256_file(path)}  {path.name}\n", encoding="ascii")


def header_bytes(target):
    family, architecture = ci.package_bridge.target_platform(target)
    header = bytearray(128)
    if family == "linux":
        header[:4] = b"\x7fELF"
        header[18:20] = (0xB7 if architecture == "arm64" else 0x3E).to_bytes(2, "little")
    elif family == "macos":
        header[:4] = b"\xcf\xfa\xed\xfe"
        cpu = 0x01000007 if architecture == "x86_64" else 0x0100000C
        header[4:8] = cpu.to_bytes(4, "little")
    else:
        header[:2] = b"MZ"
        header[0x3C:0x40] = (64).to_bytes(4, "little")
        header[64:68] = b"PE\0\0"
        header[68:70] = (0xAA64 if architecture == "arm64" else 0x8664).to_bytes(2, "little")
    return bytes(header)


def fixture_binary(target, version, commit, source_sha, *, bridge_digest=None):
    identity = {
        "schema_version": 1, "version": version, "target": target,
        "source": {"kind": "git-worktree-sha256-v2", "sha256": source_sha,
                   "base_commit": commit, "dirty": False},
    }
    if bridge_digest is None:
        bridge_files = ci.package_bridge.discover_bridge_files(ROOT / "bridge")
        bridge_digest = ci.package_bridge.bridge_manifest_digest(version, bridge_files)
    return (
        header_bytes(target)
        + b"artifact-worker\0"
        + ci.package_bridge.BUILD_IDENTITY_MARKER
        + json.dumps(identity).encode() + b"\n"
        + ci.package_bridge.BRIDGE_MANIFEST_MARKER
        + bridge_digest.encode("ascii") + b"\n"
    )


def fixture_extension(target, *, symbol=b"ReaperPluginEntry"):
    return header_bytes(target) + b"\0" + symbol + b"\0"


def package_fixture(packages, target, payload):
    archive = ci.archive_path(packages, target)
    member = f"mcp-reaper-{target}/mcp-reaper"
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr(member + ".exe", payload)
    else:
        with tarfile.open(archive, "w:gz") as bundle:
            info = tarfile.TarInfo(member)
            info.mode = 0o755
            info.size = len(payload)
            bundle.addfile(info, io.BytesIO(payload))
    checksum(archive)


def populate_packages_dir(packages, version, commit, source_sha):
    for target in ci.TARGETS:
        package_fixture(packages, target, fixture_binary(target, version, commit, source_sha))
        spec = ci.package_bridge.REAPERPKG_PLATFORMS[target]
        ext_target = spec["extension_target"]
        ext_path = packages / f"mcp-reaper-{ext_target}.{spec['extension_artifact']}"
        if not ext_path.exists():
            ext_path.write_bytes(fixture_extension(ext_target))


def test_package_all_targets(scratch):
    version = ci.package_bridge.package_version(ROOT)
    commit = ci.package_bridge.source_commit(root=ROOT)
    source_sha = ci.source_provenance.canonical_source_digest(ROOT)
    packages = scratch / "packages"
    packages.mkdir()
    populate_packages_dir(packages, version, commit, source_sha)
    for target in ci.TARGETS:
        assert ci.main(["package", "--packages", str(packages), "--target", target, "--commit", commit]) == 0
        assert ci.identity_path(packages, target).is_file()
    print("ok - package verification accepts all 6 targets including Intel Mac")


def test_reaperpkg_workflow(scratch):
    version = ci.package_bridge.package_version(ROOT)
    commit = "b" * 40
    source_sha = "c" * 64
    packages = scratch / "packages"
    packages.mkdir()
    populate_packages_dir(packages, version, commit, source_sha)

    out = scratch / "reaperpkg"
    assert ci.main(["reaperpkg", "--packages", str(packages), "--output", str(out),
                    "--commit", commit, "--clean"]) == 0
    pkg = out / f"mcp-reaper-v{version}.ReaperPkg"
    assert pkg.is_file()
    assert pkg.with_name(pkg.name + ".sha256").read_text(encoding="ascii") == (
        f"{ci.signing.sha256_file(pkg)}  {pkg.name}\n")
    report = ci.package_bridge.verify_universal_reaperpkg(
        pkg, version=version, bridge_dir=ROOT / "bridge", clean=True)
    assert set(report["targets"]) == set(ci.TARGETS)
    assert report["source_sha256"] == source_sha

    with zipfile.ZipFile(pkg) as bundle:
        names = set(bundle.namelist())
        info_txt = bundle.read("reaper-package-info.txt").decode("utf-8")
        assert f'VERSION "{version}"' in info_txt
        assert "SCRIPT_NO_REG Scripts/mcp-reaper/mcp_reaper_bridge.lua" not in info_txt
        assert "SCRIPT_NO_REG Scripts/mcp-reaper/mcp_reaper_show_executable_path.lua" in info_txt
        bridge_lua = bundle.read("Scripts/mcp-reaper/mcp_reaper_bridge.lua")
        assert b"@provides" not in bridge_lua
        assert not any(name.lower().endswith(".exe") for name in names), "ReaperPkg must not contain .exe entries"
        for target, spec in ci.package_bridge.REAPERPKG_PLATFORMS.items():
            prefix = spec["prefix"]
            exe_name = f"{prefix}/Scripts/mcp-reaper/bin/{spec['package_executable']}"
            ext_name = f"{prefix}/UserPlugins/{spec['extension_name']}"
            manifest_name = f"{prefix}/Scripts/mcp-reaper/artifact-worker.json"
            assert {exe_name, ext_name, manifest_name}.issubset(names), target
            if spec["posix"]:
                mode = (bundle.getinfo(exe_name).external_attr >> 16) & 0o777
                assert mode & 0o100, f"{exe_name} missing +x mode"
            manifest = json.loads(bundle.read(manifest_name).decode("utf-8"))
            assert manifest["owner"] == {"kind": "reaper-package", "name": "mcp-reaper"}
            assert manifest["path"] == f"bin/{spec['executable']}"
            assert manifest["bridge_manifest_sha256"] == report["bridge_manifest_sha256"]

    # Negative: missing target
    missing_dir = scratch / "missing-target"
    shutil.copytree(packages, missing_dir)
    ci.archive_path(missing_dir, "x86_64-apple-darwin").unlink()
    rejected(["reaperpkg", "--packages", str(missing_dir), "--output", str(scratch / "out-missing"),
              "--commit", commit], "Missing server archive for x86_64-apple-darwin")

    # Negative: mismatched source_sha across targets
    mismatch_dir = scratch / "mismatch-src"
    shutil.copytree(packages, mismatch_dir)
    package_fixture(mismatch_dir, "x86_64-apple-darwin",
                    fixture_binary("x86_64-apple-darwin", version, commit, "d" * 64))
    rejected(["reaperpkg", "--packages", str(mismatch_dir), "--output", str(scratch / "out-src"),
              "--commit", commit], "source digest")

    # Negative: wrong bridge manifest digest
    bad_bridge_dir = scratch / "bad-bridge"
    shutil.copytree(packages, bad_bridge_dir)
    package_fixture(bad_bridge_dir, "x86_64-unknown-linux-gnu",
                    fixture_binary("x86_64-unknown-linux-gnu", version, commit, source_sha,
                                   bridge_digest="e" * 64))
    rejected(["reaperpkg", "--packages", str(bad_bridge_dir), "--output", str(scratch / "out-bridge"),
              "--commit", commit], "bridge manifest")

    # Negative: wrong bootstrap extension architecture or missing symbol
    bad_ext_dir = scratch / "bad-ext"
    shutil.copytree(packages, bad_ext_dir)
    (bad_ext_dir / "mcp-reaper-x86_64-apple-darwin.bootstrap.dylib").write_bytes(
        fixture_extension("aarch64-apple-darwin"))
    rejected(["reaperpkg", "--packages", str(bad_ext_dir), "--output", str(scratch / "out-ext-arch"),
              "--commit", commit], "architecture does not match")
    (bad_ext_dir / "mcp-reaper-x86_64-apple-darwin.bootstrap.dylib").write_bytes(
        fixture_extension("x86_64-apple-darwin", symbol=b"WrongSymbol"))
    rejected(["reaperpkg", "--packages", str(bad_ext_dir), "--output", str(scratch / "out-ext-sym"),
              "--commit", commit], "ReaperPluginEntry")

    # Negative: malformed ReaperPkg ZIP checks (symlink, traversal, overlapping prefix)
    def copy_zip_mutating(dst, *, extra_entry=None, replace_info=None):
        with zipfile.ZipFile(pkg) as src, zipfile.ZipFile(dst, "w") as out_zip:
            for item in src.infolist():
                data = src.read(item)
                if replace_info and item.filename == "reaper-package-info.txt":
                    data = replace_info
                out_zip.writestr(item, data)
            if extra_entry:
                extra_info, extra_data = extra_entry
                out_zip.writestr(extra_info, extra_data)

    sym_pkg = scratch / "sym.ReaperPkg"
    sym_info = zipfile.ZipInfo("Scripts/mcp-reaper/link.lua")
    sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
    copy_zip_mutating(sym_pkg, extra_entry=(sym_info, b"mcp_reaper_bridge.lua"))
    try:
        ci.package_bridge.verify_universal_reaperpkg(sym_pkg)
    except ci.package_bridge.PackageError as error:
        assert "symlink" in str(error)
    else:
        raise AssertionError("symlink entry accepted")

    trav_pkg = scratch / "trav.ReaperPkg"
    copy_zip_mutating(trav_pkg, extra_entry=(zipfile.ZipInfo("Scripts/../evil.lua"), b"x"))
    try:
        ci.package_bridge.verify_universal_reaperpkg(trav_pkg)
    except ci.package_bridge.PackageError as error:
        assert "traversal" in str(error)
    else:
        raise AssertionError("traversal entry accepted")

    overlap_pkg = scratch / "overlap.ReaperPkg"
    copy_zip_mutating(overlap_pkg, extra_entry=(
        zipfile.ZipInfo("os_mac/UserPlugins/extra.dylib"), b"x"))
    try:
        ci.package_bridge.verify_universal_reaperpkg(overlap_pkg)
    except ci.package_bridge.PackageError as error:
        assert "overlapping prefix" in str(error)
    else:
        raise AssertionError("overlapping prefix accepted")

    exe_pkg = scratch / "exe.ReaperPkg"
    copy_zip_mutating(exe_pkg, extra_entry=(
        zipfile.ZipInfo("os_win_x64/Scripts/mcp-reaper/bin/extra.exe"), b"MZ"))
    try:
        ci.package_bridge.verify_universal_reaperpkg(exe_pkg)
    except ci.package_bridge.PackageError as error:
        assert ".exe" in str(error)
    else:
        raise AssertionError(".exe entry accepted")

    print("ok - universal ReaperPkg assembles and validates all 6 targets and rejects corrupt inputs")


def test_workflow_signing(scratch, generate_key):
    jobs = dict(re.findall(r"^  ([a-z]+):\n(.*?)(?=^  [a-z]+:\n|\Z)", WORKFLOW, re.M | re.S))
    tag_condition = "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
    assert tag_condition in jobs["release"]
    for target in ci.TARGETS:
        assert target in jobs["build"], f"{target} missing from CI build matrix"
    assert "reaperpkg" in jobs and "native" in jobs

    packages = scratch / "unsigned"
    packages.mkdir()
    for target in ci.TARGETS:
        package_fixture(packages, target, b"immutable detached-signing fixture " + target.encode())
    key, public, pin = generate_key(scratch)
    other_key, other_public, other_pin = generate_key(scratch, "other")
    env = {"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
    configured = {
        "ARCHIVE_SIGNING_PRIVATE_KEY": key.read_text(encoding="utf-8"),
        "ARCHIVE_SIGNING_PUBLIC_KEY": public.read_text(encoding="utf-8"),
        "ARCHIVE_SIGNING_FINGERPRINT": pin,
    }
    tag = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v0.0.0-fixture",
           "ARCHIVE_SIGNING_REF_PROTECTED": "true"}

    def invoke(command, artifacts, configuration, expected):
        result = subprocess.run(
            [sys.executable, ROOT / "scripts/release-verification.py", command,
             "--packages", artifacts, "--scratch", scratch],
            env={**env, **configuration}, check=False, capture_output=True, text=True, timeout=30)
        assert result.returncode == expected, result.stdout + result.stderr
        assert "PRIVATE KEY" not in result.stdout + result.stderr
        assert not list(scratch.glob("release-signing-*")), "ephemeral key directory survived signing"
        return result

    for event, ref in [("pull_request", "refs/pull/42/merge"), ("push", "refs/heads/main"),
                       ("workflow_dispatch", tag["GITHUB_REF"])]:
        invoke("sign", packages, {**configured, "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref}, 1)
        assert not list(packages.glob("*.signing.json"))
    invoke("sign", packages, {**configured, **tag, "ARCHIVE_SIGNING_REF_PROTECTED": "false"}, 1)
    assert not list(packages.glob("*.signing.json"))
    invoke("sign", packages, {**configured, **tag, "ARCHIVE_SIGNING_PRIVATE_KEY":
                             other_key.read_text(encoding="utf-8")}, 1)
    assert not list(packages.glob("*.sig"))

    signed = scratch / "signed"
    shutil.copytree(packages, signed, ignore=shutil.ignore_patterns("*.signing.json", "*.log"))
    invoke("sign", signed, {**configured, **tag}, 0)
    release = scratch / "downloaded"
    shutil.copytree(signed, release)
    independent = {name: value for name, value in configured.items() if name != "ARCHIVE_SIGNING_PRIVATE_KEY"}
    invoke("verify-signatures", release, independent, 0)
    result = invoke("verify-signatures", release, {
        "ARCHIVE_SIGNING_PUBLIC_KEY": other_public.read_text(encoding="utf-8"),
        "ARCHIVE_SIGNING_FINGERPRINT": other_pin,
    }, 1)
    assert "failed independent verification" in result.stderr
    target = ci.TARGETS[0]
    archive = ci.archive_path(release, target)
    archive.write_bytes(archive.read_bytes() + b"changed final byte")
    checksum(archive)
    signing_record = ci.signing_record_path(release, target)
    changed = ci.read_json(signing_record)
    changed["archive"] = ci.signing.file_ref(archive, release)
    record(signing_record, changed)
    result = invoke("verify-signatures", release, independent, 1)
    assert "failed independent verification" in result.stderr

    invoke("sign", packages, tag, 0)
    for path in packages.glob("*.signing.json"):
        assert ci.read_json(path)["archive_signature"]["state"] == "blocked"
    invoke("verify-signatures", packages, {}, 0)
    invoke("verify-signatures", packages, independent, 1)
    print("ok - simplified workflow and detached archive signatures verified")


def test_release_notes(scratch):
    tag = "v" + ci.package_bridge.package_version(ROOT)
    notes = Path("docs/releases") / f"{tag}.md"
    assert (ROOT / notes).read_text(encoding="utf-8").strip(), notes
    step = "Check release notes"
    assert WORKFLOW.index(f"- name: {step}") < WORKFLOW.index("- name: Install Rust")
    assert '--notes-file "docs/releases/$RELEASE_TAG.md"' in WORKFLOW
    if shutil.which("bash"):
        env = {**os.environ, "GITHUB_REF_NAME": tag}
        result = workflow_step(step, checkout=ROOT, env=env)
        assert result.returncode == 0, result.stderr
        (scratch / notes.parent).mkdir(parents=True)
        (scratch / notes.parent / "unreleased.md").write_text("Draft")
        for content in (None, "", "  \n"):
            if content is not None:
                (scratch / notes).write_text(content)
            result = workflow_step(step, checkout=scratch, env=env)
            assert result.returncode != 0 and notes.as_posix() in result.stderr, result.stderr
    print(f"ok - release notes for {tag} verified")


def test_release_downloads(scratch):
    version = ci.package_bridge.package_version(ROOT)
    commit = "a" * 40
    source_sha = "b" * 64
    packages = scratch / "packages"
    packages.mkdir()
    populate_packages_dir(packages, version, commit, source_sha)
    ci.package_bridge.build_universal_reaperpkg(
        packages_dir=packages, output_dir=packages, bridge_dir=ROOT / "bridge",
        version=version, source_commit_value=commit, clean=True)
    for name in ("mcp-reaper-coverage.tar.gz", "mcp-reaper-native-evidence.tar.gz", "unexpected.zip"):
        (packages / name).write_bytes(b"CI evidence, not a public download")

    output = scratch / "public"
    assert ci.main(["release-assets", "--packages", str(packages), "--output", str(output)]) == 0
    archives = {ci.archive_path(packages, target).name for target in ci.TARGETS}
    reaperpkg_name = f"mcp-reaper-v{version}.ReaperPkg"
    archives.add(reaperpkg_name)
    assert {path.name for path in output.iterdir()} == archives | {"SHA256SUMS"}
    assert (output / "SHA256SUMS").read_text() == "".join(
        f"{ci.signing.sha256_file(output / name)}  {name}\n" for name in sorted(archives))

    if shutil.which("bash") and shutil.which("sha256sum"):
        result = workflow_step("Select public release downloads", checkout=ROOT, env={
            **os.environ, "RUNNER_TEMP": str(scratch),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        })
        assert result.returncode == 0, result.stdout + result.stderr
        assert {path.name for path in (scratch / "release-assets").iterdir()} == archives | {"SHA256SUMS"}

    signature = ci.archive_path(packages, ci.TARGETS[0]).with_name(
        ci.archive_path(packages, ci.TARGETS[0]).name + ".minisig")
    signature.write_bytes(b"verified detached signature fixture")
    signed = scratch / "public-signed"
    ci.prepare_release_assets(packages, signed)
    assert (signed / signature.name).read_bytes() == signature.read_bytes()

    (packages / reaperpkg_name).unlink()
    rejected(["release-assets", "--packages", str(packages), "--output", str(scratch / "missing-pkg")],
             "Missing universal ReaperPkg")

    ci.archive_path(packages, ci.TARGETS[0]).unlink()
    rejected(["release-assets", "--packages", str(packages), "--output", str(scratch / "missing")],
             "Missing final archive")
    assert not (scratch / "missing").exists()
    print("ok - public downloads select the 6 platform archives, universal ReaperPkg, and SHA256SUMS")


def run_offline(generate_key):
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-release-tests-") as directory:
        root = Path(directory)
        for name, test in (
            ("notes", test_release_notes),
            ("package", test_package_all_targets),
            ("reaperpkg", test_reaperpkg_workflow),
            ("signing", lambda path: test_workflow_signing(path, generate_key)),
            ("downloads", test_release_downloads),
        ):
            scratch = root / name
            scratch.mkdir()
            test(scratch)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-release-standalone-") as directory:
        root = Path(directory)
        for name, test in (
            ("notes", test_release_notes),
            ("package", test_package_all_targets),
            ("reaperpkg", test_reaperpkg_workflow),
            ("downloads", test_release_downloads),
        ):
            scratch = root / name
            scratch.mkdir()
            test(scratch)
