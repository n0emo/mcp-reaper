#!/usr/bin/env python3
"""Offline exercise of the package → native → coverage → release workflow."""

import argparse
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from textwrap import dedent
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/packages.yml").read_text(encoding="utf-8")


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = load_script("release-verification")


def run(*arguments, **kwargs):
    result = subprocess.run(arguments, text=True, capture_output=True, timeout=120, **kwargs)
    if result.returncode:
        raise AssertionError(f"{arguments[0]} failed: {result.stdout}{result.stderr}")
    return result.stdout


def rejected(arguments, reason):
    with redirect_stderr(io.StringIO()) as stderr:
        status = ci.main(arguments)
    assert status == 1 and reason in stderr.getvalue(), stderr.getvalue()


def workflow_step(name, *, checkout, env):
    step = re.search(
        rf"^      - name: {re.escape(name)}\n.*?^        run: \|\n((?:^          [^\n]*\n)+)",
        WORKFLOW, re.M | re.S,
    )
    assert step, name
    return subprocess.run(["bash", "-e", "-c", dedent(step[1])], cwd=checkout, env=env,
                          capture_output=True, text=True, timeout=60)


def record(path, value):
    ci.write_json(path, value)
    return path


def checksum(path):
    path.with_name(path.name + ".sha256").write_text(
        f"{ci.signing.sha256_file(path)}  {path.name}\n", encoding="ascii")


def fixture_binary(target, version, commit, source_sha):
    family, architecture = ci.package_bridge.target_platform(target)
    header = bytearray(128)
    if family == "linux":
        header[:4] = b"\x7fELF"
        header[18:20] = (0xB7 if architecture == "arm64" else 0x3E).to_bytes(2, "little")
    elif family == "macos":
        header[:4] = b"\xcf\xfa\xed\xfe"
        header[4:8] = (0x0100000C).to_bytes(4, "little")
    else:
        header[:2] = b"MZ"
        header[0x3C:0x40] = (64).to_bytes(4, "little")
        header[64:68] = b"PE\0\0"
        header[68:70] = (0xAA64 if architecture == "arm64" else 0x8664).to_bytes(2, "little")
    identity = {
        "schema_version": 1, "version": version, "target": target,
        "source": {"kind": "git-worktree-sha256-v2", "sha256": source_sha,
                   "base_commit": commit, "dirty": False},
    }
    return bytes(header) + b"artifact-worker\0" + ci.package_bridge.BUILD_IDENTITY_MARKER + (
        json.dumps(identity).encode() + b"\n"
    )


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


def provision_fixture(binary, target, checkout, resource, log):
    """Run the actual native provisioning path without a host or executable launch."""
    assert log.is_file(), "the workflow did not create its live log before native provisioning"
    runtime = load_script("test-runtime")
    installer = load_script("install-bridge")
    resource.mkdir()
    with patch.object(installer, "_host_target", return_value=target), \
            patch.object(runtime, "_module", return_value=installer):
        result = runtime.provision_private_bridge(
            resource, binary=binary, target=target, bridge_dir=checkout / "bridge",
            source_root=checkout, version=ci.package_bridge.package_version(checkout))
    assert result["worker"].read_bytes() == binary.read_bytes()
    print("offline fixture provisioned the selected archive member")


def capture_profile(evidence, name, binary, target, version, commit):
    fixtures = load_script("test-qualification")
    common = load_script("test-reaper")
    fixture = fixtures.Fixture()
    try:
        fixture.include_sws = name == "extensions"
        fixture.revision = f"{target}-{name}"
        inventory = fixture.inventory()
        for section in ("inventory", "qualification"):
            inventory[section].update(
                architecture="x86_64" if target.startswith("x86_64") else "arm64", bridge_version=version)
        directory = evidence / "coverage-source" / name

        def capture():
            return common.write_profile_capture(directory, fixture.write_inventory(inventory), binary)

        with patch.dict(os.environ, {"MCP_REAPER_SOURCE_COMMIT": commit}):
            profile = capture()
            if name == "stock":
                for section in ("inventory", "qualification"):
                    inventory[section]["revision"] += "-restart"
                inventory["inventory"]["captured_unix_ms"] += 1000
                restart_profile = capture()
                assert restart_profile["profile_id"] != profile["profile_id"]
                assert restart_profile["reaper_build"] == profile["reaper_build"]

                for section in ("inventory", "qualification"):
                    inventory[section]["revision"] += "-other-host"
                    inventory[section]["reaper_build"] = "7.77+other-fixture"
                for provider in inventory["qualification"]["providers"]:
                    if provider["id"] == "reaper":
                        provider["version"] = "7.77+other-fixture"
                for api in inventory["catalogs"]["apis"].values():
                    api["provenance"]["reaper_build"] = "7.77+other-fixture"
                capture()
        assert profile["profile_kind"] == name
        if name == "stock":
            phases = [
                {"phase": phase, "elapsed_ms": index, "detail": "offline workflow fixture"}
                for index, phase in enumerate(("prepare", "mcp_ready", "load", "cleanup"))
            ]
            load = common.write_evidence(directory, "fixture-load.json", {"qualification": False})
            run = {"phases": phases, "target": target, "host_build": profile["reaper_build"],
                   "state": "passed", "cleanup": "confirmed",
                   "reason": "Synthetic workflow integration fixture; not a native qualification",
                   "load_report": load,
                   "process_scope": "private_process_group",
                   "build_identity": ci.binary_identity(binary.read_bytes(), target, version)}
            common.write_native_run(directory, run_id="offline-main", attempt="main",
                                    profile_id=profile["profile_id"], **run)
            common.write_native_run(directory, run_id="offline-restart", attempt="restart",
                                    previous_run_id="offline-main", profile_id=restart_profile["profile_id"], **run)
        return directory / "variants" / f"{profile['profile_id']}.json"
    finally:
        fixture.close()


def verify_manifest(packages, coverage, commit):
    settings = ROOT / "schemas" / "qualification-contexts.json"
    run(sys.executable, ROOT / "scripts/build-coverage.py", "--check", "--output", coverage,
        "--trusted-contexts", settings, "--trusted-release", settings)
    assert ci.main(["coverage-check", "--packages", str(packages), "--bundle", str(coverage),
                    "--commit", commit, "--clean"]) == 0
    return ci.read_json(coverage / "coverage.json")


def check_native_restart_negatives(directory, binding, mark_success, identity):
    restart_path = directory / "offline-restart/native-run.json"
    original = ci.read_json(restart_path)
    variants = [ci.read_json(path) for path in (directory / "variants").glob("*.json")]
    alternate_profile = next(
        variant for variant in variants if variant["reaper_build"] != original["host_build"]
    )
    different_identity = {**identity, "binary_sha256": "f" * 64}
    record(restart_path, {**original, "build_identity": different_identity})
    rejected(binding, "native attempt belongs to another executable")
    for changes in (
        {"previous_run_id": "unrelated"},
        {"host_build": alternate_profile["reaper_build"], "profile_id": alternate_profile["profile_id"]},
        {"state": "failed"},
    ):
        record(restart_path, {**original, **changes})
        assert ci.main(binding) == 0
        rejected(mark_success, "no named successful native run and restart")
    record(restart_path, original)
    assert ci.main(binding) == 0

    descriptor_path = directory / "source.json"
    descriptor = ci.read_json(descriptor_path)
    first = next(variant for variant in descriptor["variants"]
                 if variant["native_runs"]
                 and variant["native_runs"][0]["path"] == "offline-main/native-run.json")
    restart = next(variant for variant in descriptor["variants"] if variant["profile_id"] == original["profile_id"])
    first["native_runs"], restart["native_runs"] = restart["native_runs"], first["native_runs"]
    record(descriptor_path, descriptor)
    rejected(mark_success, "native run is filed under a different profile")
    assert ci.main(binding) == 0


def test_native_workflow(scratch):
    checkout = scratch / "checkout"
    run("git", "clone", "--quiet", "--shared", "--", ROOT, checkout)
    commit = run("git", "-C", checkout, "rev-parse", "HEAD").strip()
    assert not run("git", "-C", checkout, "status", "--porcelain")
    packages, downloads = scratch / "packages", scratch / "downloads"
    packages.mkdir()
    downloads.mkdir()
    inputs, coverage = scratch / "coverage-input", scratch / "coverage"
    version = ci.package_bridge.package_version(checkout)
    source_sha = ci.source_provenance.canonical_source_digest(checkout)
    source_file = checkout / "bridge" / "mcp_reaper_bridge.lua"
    original = source_file.read_bytes()
    package_args = ["--packages", str(packages), "--commit", commit]
    with patch.object(ci, "ROOT", checkout):
        for target in ci.TARGETS:
            package_fixture(packages, target, fixture_binary(target, version, commit, source_sha))
            assert ci.main(["package", *package_args, "--target", target, "--clean"]) == 0
        assert ci.main(["package-check", *package_args, "--clean"]) == 0
        for target in ci.LINUX_TARGETS:
            arch = target.split("-")[0]
            runner = scratch / arch
            runner.mkdir()
            (runner / "packages").symlink_to(packages, target_is_directory=True)
            tools = runner / "bin"
            tools.mkdir()
            for tool in ("python3", "xvfb-run"):
                wrapper = tools / tool
                entrypoint = shlex.join([sys.executable, __file__, "--workflow-tool", tool])
                wrapper.write_text(f'#!/bin/sh\nexec {entrypoint} "$@"\n', encoding="utf-8")
                wrapper.chmod(0o700)
            binary = runner / "verified-package" / "mcp-reaper"
            evidence = runner / "native-evidence"
            args = [*package_args, "--target", target, "--binary", str(binary), "--clean"]
            env = {"PATH": str(tools) + os.pathsep + os.environ["PATH"], "RUNNER_TEMP": str(runner),
                   "GITHUB_SHA": commit, "GITHUB_REF_TYPE": "tag", "TARGET": target,
                   "PYTHONDONTWRITEBYTECODE": "1"}
            result = workflow_step("Extract the exact packaged server", checkout=checkout, env=env)
            assert result.returncode == 0, result.stdout + result.stderr
            evidence_args = ["--evidence", str(evidence)]
            native_step = "Run isolated real-host suites"
            result = workflow_step(native_step, checkout=checkout,
                                   env={**env, "FIXTURE_RESOURCE": str(scratch / f"provision-{arch}")})
            assert result.returncode == 0, result.stdout + result.stderr
            assert ci.source_provenance.canonical_source_digest(checkout) == source_sha
            source_file.write_bytes(original + b"\n-- source mutation fixture\n")
            try:
                result = workflow_step(native_step, checkout=checkout,
                                       env={**env, "FIXTURE_RESOURCE": str(scratch / f"rejected-{arch}")})
                assert result.returncode != 0
                assert "does not match the selected binary" in (evidence / "native-tests.log").read_text(encoding="utf-8")
            finally:
                source_file.write_bytes(original)
            variant_path = capture_profile(evidence, "stock", binary, target, version, commit)
            capture_profile(evidence, "extensions", binary, target, version, commit)
            binding = ["native-bind", *args, *evidence_args]
            alternate = binary.read_bytes()
            binary.chmod(0o700)
            binary.write_bytes(alternate + b"different output, same source and version")
            rejected(binding, "native executable differs from the package")
            binary.write_bytes(alternate)
            binary.chmod(0o500)
            variant = ci.read_json(variant_path)
            record(variant_path, {**variant, "source_identity": {**variant["source_identity"], "extra": True}})
            rejected(binding, "source_identity fields")
            other_target = next(value for value in ci.LINUX_TARGETS if value != target)
            record(variant_path, {**variant, "target": other_target})
            rejected(binding, "profile")
            record(variant_path, variant)
            assert ci.main(binding) == 0
            mark_success = ["native-success", *evidence_args]
            check_native_restart_negatives(variant_path.parent.parent, binding, mark_success,
                                           ci.binary_identity(binary.read_bytes(), target, version))
            assert ci.main(mark_success) == 0
            descriptor = variant_path.parent.parent / "source.json"
            actual = ci.read_json(descriptor)["variants"][0]["source_identity"]
            full = ci.read_json(evidence / ci.BUILD_RECORD)
            assert set(actual) == {"kind", "sha256", "base_commit", "dirty", "binary_sha256"}
            assert actual["binary_sha256"] == ci.signing.sha256_file(binary) == full["binary_sha256"]
            shutil.copytree(evidence, downloads / f"native-test-evidence-{arch}")

        gather = ["native-inputs", *package_args, "--downloads", str(downloads)]
        missing = downloads / "native-test-evidence-aarch64"
        moved = scratch / "temporarily-missing"
        missing.rename(moved)
        rejected([*gather, "--clean"], "missing required bound Linux native input")
        partial = scratch / "partial"
        assert ci.main([*gather, "--output", str(partial)]) == 0
        assert not (partial / "matrix" / "aarch64").exists()
        settings = ROOT / "schemas" / "qualification-contexts.json"
        partial_bundle = scratch / "partial-coverage"
        run(sys.executable, ROOT / "scripts/build-coverage.py", "--input", partial, "--output", partial_bundle,
            "--contexts", settings)
        run(sys.executable, ROOT / "scripts/build-coverage.py", "--check", "--output", partial_bundle,
            "--trusted-contexts", settings, "--trusted-release", settings)
        partial_targets = ci.read_json(partial_bundle / "coverage.json")["targets"]
        assert partial_targets["x86_64-unknown-linux-gnu"]["native_status"] == "measured"
        assert partial_targets["aarch64-unknown-linux-gnu"]["native_status"] == "untested"
        moved.rename(missing)
        marker = missing / ci.NATIVE_SUCCESS
        success = marker.read_bytes()
        marker.unlink()
        rejected([*gather, "--clean"], "missing successful required Linux native input")
        marker.write_bytes(success)
        assert ci.main([*gather, "--output", str(inputs), "--clean"]) == 0
        run(sys.executable, ROOT / "scripts/build-coverage.py", "--input", inputs, "--output", coverage,
            "--contexts", settings)
        manifest = verify_manifest(packages, coverage, commit)
        for target in ci.LINUX_TARGETS:
            assert len(manifest["targets"][target]["profiles"]) == 4, manifest["targets"][target]
        verified = ci.load_coverage_module().verify_bundle(coverage, contexts_path=settings, trusted_release=settings)
        for attempts in verified["native_runs"].values():
            if attempts:
                first, restart = sorted(attempts, key=lambda attempt: attempt["attempt"])
                assert first["profile_id"] != restart["profile_id"]
                assert first["host_build"] == restart["host_build"]
        target, other_target = ci.LINUX_TARGETS
        summary = manifest["targets"][target]
        check = ["coverage-check", *package_args, "--bundle", str(coverage), "--clean"]
        native_runs = summary.pop("native_runs")
        totals_path = coverage / "summary.json"
        totals = ci.read_json(totals_path)
        original_totals = totals_path.read_bytes()
        totals["targets"][target]["native_attempts"] = 0
        record(totals_path, totals)
        record(coverage / "coverage.json", manifest)
        rejected(check, "coverage omits a successful packaged native run and restart")
        summary["native_runs"] = native_runs
        totals_path.write_bytes(original_totals)
        profile_ref = summary["profiles"][0]["profile"]
        profile_path = coverage / profile_ref["path"]
        profile = ci.read_json(profile_path)
        original_digest = profile["source_identity"]["binary_sha256"]
        profile["source_identity"]["binary_sha256"] = ci.binary_identity(
            ci.archived_executable(ci.archive_path(packages, target), target) + b"alternate same-source binary",
            target, version)["binary_sha256"]
        record(profile_path, profile)
        profile_ref.update(ci.qualification.file_reference(coverage, profile_path.relative_to(coverage).as_posix(), "profile"))
        record(coverage / "coverage.json", manifest)
        rejected(check, "coverage profile identity differs from the archive member")
        profile["source_identity"]["binary_sha256"] = original_digest
        profile["target"] = other_target
        record(profile_path, profile)
        profile_ref.update(ci.qualification.file_reference(coverage, profile_path.relative_to(coverage).as_posix(), "profile"))
        record(coverage / "coverage.json", manifest)
        rejected(check, "coverage profile target/commit/version differs from the package")
    print("ok - offline package/native/coverage sequence for both Linux slots, including distinct restart profiles")


def test_workflow_signing(scratch, generate_key):
    jobs = dict(re.findall(r"^  ([a-z]+):\n(.*?)(?=^  [a-z]+:\n|\Z)", WORKFLOW, re.M | re.S))
    tag_condition = "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
    assert tag_condition in jobs["sign"] and tag_condition in jobs["release"]
    assert "environment: release-signing" in jobs["sign"]
    assert "secrets." not in "".join(job for name, job in jobs.items() if name != "sign")
    assert jobs["sign"].count("secrets.") == 1
    assert "vars.MCP_REAPER_ARCHIVE_SIGNING_PUBLIC_KEY" in jobs["release"]
    assert "vars.MCP_REAPER_ARCHIVE_SIGNING_FINGERPRINT" in jobs["release"]
    assert "native-command --evidence" in jobs["native"]
    assert jobs["native"].count('--binary "$RUNNER_TEMP/verified-package/mcp-reaper"') == 3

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
    print("ok - branch/PR/dispatch cannot sign; disposable tag signatures and explicit blocked state verified")


def test_reapack_workflow(scratch):
    packager = ci.package_bridge
    version = packager.package_version(ROOT)
    commit = "b" * 40
    bridge = ROOT / "bridge"
    sources = packager.discover_bridge_files(bridge)
    target = ci.TARGETS[0]
    name = f"mcp-reaper-{target}"
    templates = (
        f"https://releases.example.org/{commit}/$path",
        "https://releases.example.org/{source_commit}/$path",
        "https://releases.example.org/{version}/$path",
        "https://releases.example.org/{source_commit}/{version}/$path",
    )
    for number, template in enumerate(templates):
        output = scratch / str(number)
        output.mkdir()

        def fake_indexer(indexer, repo, index_path, *, version, entry, modules, category_name, url_template):
            root = ET.Element("index", version="1", name="mcp-reaper")
            category = ET.SubElement(root, "category", name=category_name)
            script = ET.SubElement(category, "reapack", name=entry, type="script")
            release = ET.SubElement(script, "version", name=version)
            ET.SubElement(release, "source", main="main").text = url_template.replace(
                "$path", f"{category_name}/{entry}")
            for module in modules:
                ET.SubElement(release, "source", file=module).text = url_template.replace(
                    "$path", f"{category_name}/{module}")
            ET.ElementTree(root).write(index_path, encoding="utf-8")
            return {"state": "verified", "indexer_version": packager.PINNED_INDEXER_VERSION,
                    "package_version": version}

        hosted = {}

        def fetch(url):
            assert url in hosted, url
            return hosted[url].read_bytes()

        tree, _ = packager._compose_source_tree(
            output, bridge_files=sources, version=version, author="Fixture", bridge_dir=bridge)
        resolved = template.replace("{source_commit}", commit).replace("{version}", version)
        hosted.update({
            resolved.replace("$path", f"mcp-reaper/{source.name}"): tree / "mcp-reaper" / source.name
            for source in sources
        })
        expected = ["reapack", "--packages", str(output), "--commit", commit, "--target", target, "--public"]
        with patch.object(packager, "_run_indexer", side_effect=fake_indexer), \
                patch.object(packager, "_fetch_url", side_effect=fetch), \
                patch.dict(os.environ, {"MCP_REAPER_REAPACK_URL_TEMPLATE": template}):
            report = packager.build(output=output, bridge_dir=bridge, version=version, server_target=target,
                                    source_commit_value=commit, url_template=template, public=True)
            record(output / f"{name}.bridge-package-report.json", report)
            assert ci.main(expected) == 0
            assert ci.main([*expected, "--downloaded"]) == 0
            with patch.object(packager, "_fetch_url", return_value=b"wrong hosted bytes"):
                rejected(expected, "Hosted source does not match the exact generated bytes")
                rejected([*expected, "--downloaded"], "Hosted source does not match the exact generated bytes")
            for invalid in ("https://releases.example.org/{unknown}/$path", "file:///tmp/$path",
                            "https://127.0.0.1/$path"):
                with patch.dict(os.environ, {"MCP_REAPER_REAPACK_URL_TEMPLATE": invalid}):
                    rejected(expected, "packaging" if "{" not in invalid else "unsupported placeholder")
                    rejected([*expected, "--downloaded"], "packaging" if "{" not in invalid else "unsupported placeholder")
            (tree / "mcp-reaper" / sources[0].name).unlink()
            rejected(expected, "staged source is missing")
    print("ok - both ReaPack workflow validators exercise the shared literal/placeholder URL and hosted-byte check")


def test_release_downloads(scratch):
    packages = scratch / "packages"
    packages.mkdir()
    for target in ci.TARGETS:
        package_fixture(packages, target, b"verified package fixture")
        record(packages / f"mcp-reaper-{target}.signing.json", {"state": "blocked"})
    (packages / "mcp-reaper-aarch64-apple-darwin.bridge-reapack.tar.gz").write_bytes(b"verified ReaPack fixture")
    for name in ("mcp-reaper-coverage.tar.gz", "mcp-reaper-native-evidence.tar.gz", "unexpected.zip"):
        (packages / name).write_bytes(b"CI evidence, not a public download")
    output = scratch / "public"
    assert ci.main(["release-assets", "--packages", str(packages), "--output", str(output)]) == 0
    archives = {ci.archive_path(packages, target).name for target in ci.TARGETS}
    archives.add("mcp-reaper-reapack.tar.gz")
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
    ci.archive_path(packages, ci.TARGETS[0]).unlink()
    rejected(["release-assets", "--packages", str(packages), "--output", str(scratch / "missing")],
             "Missing final archive")
    assert not (scratch / "missing").exists()
    print("ok - public downloads exclude metadata, duplicate bridges and qualification archives")


def run_offline(generate_key):
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-release-tests-") as directory:
        root = Path(directory)
        for name, test in (
            ("native", test_native_workflow),
            ("signing", lambda path: test_workflow_signing(path, generate_key)),
            ("reapack", test_reapack_workflow),
            ("downloads", test_release_downloads),
        ):
            scratch = root / name
            scratch.mkdir()
            test(scratch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow-tool", required=True, choices=["python3", "xvfb-run"])
    args, command = parser.parse_known_args()
    checkout = Path.cwd()
    if args.workflow_tool == "python3":
        assert command[0] == "scripts/release-verification.py"
        ci.ROOT = checkout
        raise SystemExit(ci.main(command[1:]))
    assert command[:-1] == ["-a", "bash", "scripts/test-native.sh", "--binary"]
    provision_fixture(Path(command[-1]), os.environ["TARGET"], checkout,
                      Path(os.environ["FIXTURE_RESOURCE"]), Path(os.environ["RUNNER_TEMP"]) / "native-evidence/native-tests.log")
