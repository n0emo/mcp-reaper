#!/usr/bin/env python3
"""Verify the packages, native inputs, and signing outputs of Packages CI."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import qualification
import signing
import source_provenance


ROOT = Path(__file__).resolve().parents[1]
BUILD_RECORD = "packaged-build-identity.json"
NATIVE_SUCCESS = "packaged-native-success.json"
LINUX_TARGETS = ("x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu")
TARGETS = signing.TARGETS

spec = importlib.util.spec_from_file_location("package_bridge", ROOT / "scripts/package-bridge.py")
package_bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package_bridge)


class VerificationError(RuntimeError):
    pass


def read_json(path):
    value = qualification.load_json(path)
    if not isinstance(value, dict):
        raise VerificationError(f"{path}: expected a JSON object")
    return value


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def archive_path(packages, target):
    extension = "zip" if "-windows-" in target else "tar.gz"
    return packages / f"mcp-reaper-{target}.{extension}"


def identity_path(packages, target):
    return packages / f"mcp-reaper-{target}.build-identity.json"


def checked_archive(packages, target):
    archive = archive_path(packages, target)
    if not archive.is_file():
        raise VerificationError(f"Missing final archive for {target}: {archive.name}")
    expected = f"{signing.sha256_file(archive)}  {archive.name}\n"
    if archive.with_name(archive.name + ".sha256").read_text(encoding="ascii") != expected:
        raise VerificationError(f"{archive.name}: incorrect final archive checksum")
    return archive


def prepare_release_assets(packages, output):
    """Select public downloads: 6 platform archives, universal ReaperPkg, and SHA256SUMS."""
    version = package_bridge.package_version(ROOT)
    archives = [checked_archive(packages, target) for target in TARGETS]
    reaperpkg = packages / f"mcp-reaper-v{version}.ReaperPkg"
    if not reaperpkg.is_file():
        raise VerificationError(f"Missing universal ReaperPkg: {reaperpkg.name}")
    reaperpkg_checksum = reaperpkg.with_name(reaperpkg.name + ".sha256")
    if not reaperpkg_checksum.is_file():
        raise VerificationError(f"Missing ReaperPkg checksum sidecar: {reaperpkg_checksum.name}")
    expected_pkg_sha = f"{signing.sha256_file(reaperpkg)}  {reaperpkg.name}\n"
    if reaperpkg_checksum.read_text(encoding="ascii") != expected_pkg_sha:
        raise VerificationError(f"{reaperpkg.name}: incorrect ReaperPkg checksum")
    package_bridge.verify_universal_reaperpkg(
        reaperpkg, version=version, expected_targets=TARGETS, bridge_dir=ROOT / "bridge", clean=True)
    output.mkdir(parents=True, exist_ok=False)
    downloads = []
    for artifact in [*archives, reaperpkg]:
        destination = output / artifact.name
        shutil.copyfile(artifact, destination)
        downloads.append(destination)
        for suffix in (".sig", ".minisig"):
            signature = artifact.with_name(artifact.name + suffix)
            if signature.is_file():
                shutil.copyfile(signature, output / signature.name)
    (output / "SHA256SUMS").write_text("".join(
        f"{signing.sha256_file(path)}  {path.name}\n" for path in sorted(downloads)
    ), encoding="ascii")


def archived_executable(archive, target):
    folder = f"mcp-reaper-{target}"
    if archive.suffix == ".zip":
        name = f"{folder}/mcp-reaper.exe"
        with zipfile.ZipFile(archive) as bundle:
            members = [entry for entry in bundle.infolist() if entry.filename == name]
            if len(members) != 1 or stat.S_ISLNK(members[0].external_attr >> 16):
                raise VerificationError(f"{archive.name}: expected one regular {name}")
            return bundle.read(members[0])
    name = f"{folder}/mcp-reaper"
    with tarfile.open(archive, "r:gz") as bundle:
        members = [entry for entry in bundle if entry.name == name]
        if len(members) != 1 or not members[0].isfile() or not (members[0].mode & 0o111):
            raise VerificationError(f"{archive.name}: expected one executable {name}")
        with bundle.extractfile(members[0]) as member:
            return member.read()


def binary_identity(payload, target, version):
    identity = package_bridge.extract_build_identity(
        payload, expected_version=version, expected_target=target)
    if package_bridge.binary_architecture_from_bytes(payload) != package_bridge.target_platform(target):
        raise VerificationError(f"{target}: server architecture does not match the binary target")
    return {**identity, "binary_sha256": hashlib.sha256(payload).hexdigest()}


def verified_package(packages, target, *, version, commit, source_sha, clean, write=False):
    archive = checked_archive(packages, target)
    payload = archived_executable(archive, target)
    identity = binary_identity(payload, target, version)
    source = identity["source"]
    if source["base_commit"] != commit or source["sha256"] != source_sha:
        raise VerificationError(f"{target}: the archive source differs from the authenticated checkout")
    if clean and source["dirty"]:
        raise VerificationError(f"{target}: the archive needs a clean release source identity")
    sidecar = identity_path(packages, target)
    if write:
        write_json(sidecar, identity)
    elif read_json(sidecar) != identity:
        raise VerificationError(f"{target}: build identity sidecar differs from the archive member")
    return identity, payload


def extract_native_binary(args):
    _, payload = verified_package(
        args.packages, args.target, version=args.version, commit=args.commit,
        source_sha=source_provenance.canonical_source_digest(ROOT), clean=args.clean)
    args.binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with args.binary.open("xb") as handle:
        handle.write(payload)
    args.binary.chmod(0o500)


def run_native_command(evidence, command):
    """Keep the live log outside the authenticated checkout and preserve exit status."""
    if not command:
        raise VerificationError("Native command is missing")
    evidence = evidence.resolve()
    if evidence.is_relative_to(ROOT):
        raise VerificationError("Native evidence must be outside the authenticated checkout")
    evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (evidence / "native-tests.log").open("ab") as log:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            for line in child.stdout:
                log.write(line)
                log.flush()
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            status = child.wait()
    return status if status >= 0 else 128 - status


def flat_source(identity):
    return {**identity["source"], "binary_sha256": identity["binary_sha256"]}


def source_descriptors(evidence):
    return sorted((evidence / "coverage-source").rglob("source.json"))


def load_coverage_module():
    coverage_spec = importlib.util.spec_from_file_location(
        "release_build_coverage", Path(__file__).with_name("build-coverage.py"))
    coverage = importlib.util.module_from_spec(coverage_spec)
    coverage_spec.loader.exec_module(coverage)
    return coverage


def bind_native(args):
    evidence = args.evidence.resolve()
    if evidence.is_relative_to(ROOT):
        raise VerificationError("Native evidence must be outside the authenticated checkout")
    expected, _ = verified_package(
        args.packages, args.target, version=args.version, commit=args.commit,
        source_sha=source_provenance.canonical_source_digest(ROOT), clean=args.clean)
    if binary_identity(args.binary.read_bytes(), args.target, args.version) != expected:
        raise VerificationError(f"{args.target}: the native executable differs from the package")
    coverage_root = evidence / "coverage-source"
    captures = {path.parent for path in coverage_root.glob("**/variants") if path.is_dir()}
    captures.update(path.parent.parent for path in coverage_root.glob("**/native-run.json"))
    if captures:
        coverage = load_coverage_module()
        for directory in sorted(captures):
            coverage.collect_source(directory, binary=args.binary, commit=args.commit,
                                    build_version=args.version)
    descriptors = []
    bound_identity = flat_source(expected)
    for path in source_descriptors(evidence):
        source = read_json(path)
        if (source.get("schema_version"), source.get("commit"), source.get("build_version")) != (
            1, args.commit, args.version
        ):
            raise VerificationError(f"{path}: native descriptor commit/version does not match the package")
        for variant in source["variants"]:
            if (variant.get("target"), variant.get("commit", args.commit),
                variant.get("bridge_version", args.version)) != (args.target, args.commit, args.version):
                raise VerificationError(f"{path}: variant target/commit/version does not match the package")
            if variant.get("source_identity", bound_identity) != bound_identity:
                raise VerificationError(f"{path}: existing profile identity differs from the package")
            variant["source_identity"] = bound_identity
        descriptors.append((path, source))
    for path, source in descriptors:
        write_json(path, source)
    evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(evidence / BUILD_RECORD, expected)


def check_native_descriptors(evidence, expected):
    profiles = {}
    runs = []
    for path in source_descriptors(evidence):
        source = read_json(path)
        if (source.get("schema_version"), source.get("commit"), source.get("build_version")) != (
            1, expected["source"]["base_commit"], expected["version"]
        ):
            raise VerificationError(f"{path}: native descriptor commit/version differs from the package")
        for variant in source["variants"]:
            if (variant["target"], variant.get("commit", source["commit"]),
                variant.get("bridge_version", source["build_version"]), variant["source_identity"]) != (
                expected["target"], source["commit"], expected["version"], flat_source(expected)
            ):
                raise VerificationError(f"{path}: native variant differs from the archive member")
            if "profile_id" in variant:
                profile_id = variant["profile_id"]
                if profile_id in profiles:
                    raise VerificationError(f"{path}: duplicate native profile {profile_id}")
                profiles[profile_id] = variant["reaper_build"]
        for descriptor in [source, *source["variants"]]:
            for entry in descriptor.get("native_runs", []):
                if isinstance(entry, str):
                    entry = qualification.file_reference(path.parent, entry, "captured native run")
                qualification.verify_file(path.parent, entry, "captured native run")
                native_path = qualification.safe_resolve(path.parent, entry["path"], "captured native run")
                for run in qualification.load_native_runs([native_path], path.parent):
                    if run["target"] != expected["target"] or run.get("build_identity", expected) != expected:
                        raise VerificationError(f"{native_path}: native run names a different package")
                    if run["profile_id"] != descriptor.get("profile_id"):
                        raise VerificationError(f"{native_path}: native run is filed under a different profile")
                    runs.append(run)
    return profiles, runs


def has_passed_restart(runs, identity, profiles):
    if len({run["run_id"] for run in runs}) != len(runs):
        raise VerificationError(f"{identity['target']}: duplicate native run ID")
    passed = [
        run for run in runs
        if run["state"] == "passed" and run["cleanup"] == "confirmed"
        and run["target"] == identity["target"] and run.get("build_identity") == identity
        and profiles.get(run["profile_id"]) == run["host_build"]
    ]
    main = {run["run_id"]: run for run in passed if run.get("attempt") == "main"}
    for restart in passed:
        if restart.get("attempt") != "restart":
            continue
        first = main.get(restart["previous_run_id"])
        if (first and first["host_build"] == restart["host_build"]
                and first["started_utc"] <= restart["started_utc"]):
            return True
    return False


def mark_native_success(evidence):
    identity = read_json(evidence / BUILD_RECORD)
    profiles, runs = check_native_descriptors(evidence, identity)
    if not has_passed_restart(runs, identity, profiles):
        raise VerificationError(f"{identity['target']}: no named successful native run and restart for the package")
    write_json(evidence / NATIVE_SUCCESS, identity)


def collect_native_inputs(downloads, packages, *, version, commit, clean, output=None):
    """Validate both architecture artifacts and keep each descriptor's relative paths."""
    source_sha = source_provenance.canonical_source_digest(ROOT)
    for target in LINUX_TARGETS:
        arch = target.split("-", 1)[0]
        evidence = downloads / f"native-test-evidence-{arch}"
        if not (evidence / BUILD_RECORD).is_file():
            if clean:
                raise VerificationError(f"{target}: missing required bound Linux native input")
            print(f"{target}: no verified native input; this coverage bundle is partial")
            continue
        identity, _ = verified_package(packages, target, version=version, commit=commit,
                                      source_sha=source_sha, clean=clean)
        if read_json(evidence / BUILD_RECORD) != identity:
            raise VerificationError(f"{target}: native build record differs from the release package")
        profiles, runs = check_native_descriptors(evidence, identity)
        marked = (evidence / NATIVE_SUCCESS).is_file()
        if clean and (not marked or not has_passed_restart(runs, identity, profiles)):
            raise VerificationError(f"{target}: missing successful required Linux native input")
        if marked and read_json(evidence / NATIVE_SUCCESS) != identity:
            raise VerificationError(f"{target}: successful native run names a different package")
        if output is not None and source_descriptors(evidence):
            shutil.copytree(evidence / "coverage-source", output / "matrix" / arch)
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
        sources = [path.parent.relative_to(output).as_posix()
                   for path in sorted((output / "matrix").rglob("source.json"))]
        write_json(output / "source.json", {
            "schema_version": 1, "build_version": version, "commit": commit,
            "variants": [], "sources": sources,
        })


def verify_coverage(bundle, packages, *, version, commit, clean, trusted_contexts, trusted_release):
    manifest = read_json(bundle / "coverage.json")
    if (manifest["commit"], manifest["build_version"]) != (commit, version):
        raise VerificationError("Coverage commit or version differs from the release checkout")
    if set(manifest["targets"]) != set(TARGETS):
        raise VerificationError("Coverage does not contain all five target slots")
    source_sha = source_provenance.canonical_source_digest(ROOT)
    required_native = {}
    for target in TARGETS:
        identity, _ = verified_package(packages, target, version=version, commit=commit,
                                      source_sha=source_sha, clean=clean)
        summary = manifest["targets"][target]
        if clean and target in LINUX_TARGETS and (
            summary["native_status"] != "measured" or not summary["profiles"]
        ):
            raise VerificationError(f"{target}: missing required Linux coverage profile")
        profiles = {}
        for row in summary["profiles"]:
            profile = qualification.loads_strict(
                qualification.verify_file(bundle, row["profile"], "release profile").decode("utf-8"), "release profile")
            if (profile["target"], profile["commit"], profile["bridge_version"]) != (target, commit, version):
                raise VerificationError(f"{target}: coverage profile target/commit/version differs from the package")
            if profile.get("source_identity") != flat_source(identity):
                raise VerificationError(f"{target}: coverage profile identity differs from the archive member")
            profiles[profile["profile_id"]] = profile["reaper_build"]
        if clean and target in LINUX_TARGETS:
            required_native[target] = (identity, profiles)
    verified = load_coverage_module().verify_bundle(
        bundle, contexts_path=trusted_contexts, trusted_release=trusted_release)
    for target, (identity, profiles) in required_native.items():
        if not has_passed_restart(verified["native_runs"][target], identity, profiles):
            raise VerificationError(f"{target}: coverage omits a successful packaged native run and restart")


def verify_reapack(args):
    template = os.environ.get("MCP_REAPER_REAPACK_URL_TEMPLATE")
    targets = (args.target,) if args.target else TARGETS
    for target in targets:
        name = f"mcp-reaper-{target}"
        report = read_json(args.packages / f"{name}.bridge-package-report.json")
        if (report["target"], report["source_commit"], report["version"], report["format"]) != (
            target, args.commit, args.version, "ReaPack"
        ):
            raise VerificationError(f"{target}: ReaPack report target/commit/version differs from the package")
        indexer = report["indexer"]
        if (indexer["state"], indexer.get("indexer_version"), indexer.get("package_version")) != (
            "verified", package_bridge.PINNED_INDEXER_VERSION, args.version
        ):
            raise VerificationError(f"{target}: ReaPack index was not verified by the pinned indexer")
        archive = args.packages / f"{name}.bridge-reapack.tar.gz"
        if package_bridge.file_record(archive) != report["package"]["archive"]:
            raise VerificationError(f"{target}: ReaPack archive differs from the verified package report")
        if args.downloaded:
            location = {"archive": archive}
        else:
            location = {"tree": args.packages / f"reapack-{args.version}"}
        result = package_bridge.verify_reapack_publication(
            **location, url_template=template, commit=args.commit, version=args.version,
            public=args.public)
        if args.public and (
            report["public"]["state"] != "verified"
            or report["public"]["url_template"] != result["url_template"]
            or report["public"]["files"] != result["files"]
        ):
            raise VerificationError(f"{target}: hosted byte verification does not match the producer report")
        print(f"{target}: verified {result['files']} ReaPack sources ({result['hosted_bytes']} hosted bytes)")


def signing_configuration():
    backend = os.environ.get("ARCHIVE_SIGNING_BACKEND") or "openssl"
    public = os.environ.get("ARCHIVE_SIGNING_PUBLIC_KEY", "")
    pin = os.environ.get("ARCHIVE_SIGNING_FINGERPRINT", "")
    if bool(public) != bool(pin):
        raise VerificationError("Both the independently configured public trust root and fingerprint are required")
    if backend not in signing.SIGNATURE_SUFFIX:
        raise VerificationError("Unsupported archive signing backend")
    return backend, public, pin


def write_key(path, content):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
        if not content.endswith("\n"):
            handle.write("\n")


def signing_record_path(packages, target):
    return packages / f"mcp-reaper-{target}.signing.json"


def sign_release(packages, scratch):
    if os.environ.get("GITHUB_EVENT_NAME") != "push" or not os.environ.get("GITHUB_REF", "").startswith("refs/tags/v"):
        raise VerificationError("Release signing requires a version tag push")
    private = os.environ.pop("ARCHIVE_SIGNING_PRIVATE_KEY", "")
    if private and os.environ.get("ARCHIVE_SIGNING_REF_PROTECTED") != "true":
        raise VerificationError("Private release signing requires a protected version tag")
    backend, public, pin = signing_configuration()
    if private and not public:
        raise VerificationError("Release signing key requires an independently pinned public identity")
    archives = {target: checked_archive(packages, target) for target in TARGETS}
    with tempfile.TemporaryDirectory(prefix="release-signing-", dir=scratch) as temporary:
        keys = Path(temporary)
        flags = ["--allow-blocked"]
        if private:
            key = keys / "private.key"
            trust = keys / "public.key"
            write_key(key, private)
            write_key(trust, public)
            del private
            flags = ["--key", str(key), "--public-key", str(trust), "--fingerprint", pin]
        for target, archive in archives.items():
            result = signing.main([
                "sign", "--archive", str(archive), "--target", target, "--backend", backend,
                "--record", str(signing_record_path(packages, target)), *flags,
            ])
            if result != signing.EXIT_OK:
                raise VerificationError(f"{target}: final archive signing failed")


def verify_signatures(packages, scratch):
    backend, public, pin = signing_configuration()
    with tempfile.TemporaryDirectory(prefix="release-trust-", dir=scratch) as temporary:
        trust = Path(temporary) / "public.key"
        if public:
            write_key(trust, public)
        for target in TARGETS:
            archive = checked_archive(packages, target)
            record = read_json(signing_record_path(packages, target))
            if (record.get("schema_version"), record.get("target"), record.get("archive")) != (
                1, target, signing.file_ref(archive, packages)
            ):
                raise VerificationError(f"{target}: signing record does not describe the downloaded archive")
            check = record["archive_signature"]
            signature = archive.with_name(archive.name + signing.SIGNATURE_SUFFIX[backend])
            if not public:
                signatures = [archive.with_name(archive.name + suffix) for suffix in signing.SIGNATURE_SUFFIX.values()]
                if check["state"] != "blocked" or not check.get("reason") or any(path.exists() for path in signatures):
                    raise VerificationError(f"{target}: unsigned release needs explicit blocked signing evidence")
                continue
            result = signing.main([
                "verify", "--archive", str(archive), "--target", target, "--backend", backend,
                "--trust-root", str(trust), "--fingerprint", pin, "--require-signature",
            ])
            if result != signing.EXIT_OK:
                raise VerificationError(f"{target}: detached archive signature failed independent verification")
            fingerprint, key_id = signing.trust_fingerprint(backend, trust, Path(temporary))
            if (check["state"], check.get("identity"), check.get("proof")) != (
                "verified", signing.identity_for(backend, fingerprint, key_id), signing.file_ref(signature, packages)
            ):
                raise VerificationError(f"{target}: signing record does not match the independently verified signature")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    public = commands.add_parser("release-assets")
    public.add_argument("--packages", required=True, type=Path)
    public.add_argument("--output", required=True, type=Path)
    for name in ("package", "package-check", "reaperpkg", "native-extract", "native-bind", "native-inputs", "coverage-check", "reapack"):
        command = commands.add_parser(name)
        command.add_argument("--packages", required=True, type=Path)
        command.add_argument("--commit", default=os.environ.get("GITHUB_SHA"), required="GITHUB_SHA" not in os.environ)
        if name != "reapack":
            command.add_argument("--clean", action="store_true")
        if name == "reaperpkg":
            command.add_argument("--output", required=True, type=Path)
            command.add_argument("--targets", nargs="+", choices=TARGETS, default=list(TARGETS))
        if name in ("package", "native-extract", "native-bind"):
            command.add_argument("--target", required=True, choices=TARGETS if name == "package" else LINUX_TARGETS)
        if name in ("native-extract", "native-bind"):
            command.add_argument("--binary", required=True, type=Path)
        if name == "native-bind":
            command.add_argument("--evidence", required=True, type=Path)
        if name == "native-inputs":
            command.add_argument("--downloads", required=True, type=Path)
            command.add_argument("--output", type=Path)
        if name == "coverage-check":
            command.add_argument("--bundle", required=True, type=Path)
            command.add_argument("--trusted-contexts", default=qualification.DEFAULT_CONTEXTS, type=Path)
            command.add_argument("--trusted-release", default=qualification.DEFAULT_CONTEXTS, type=Path)
        if name == "reapack":
            command.add_argument("--target", choices=TARGETS)
            command.add_argument("--downloaded", action="store_true")
            command.add_argument("--public", "--clean", action="store_true", dest="public")
    for name in ("native-command", "native-success"):
        command = commands.add_parser(name)
        command.add_argument("--evidence", required=True, type=Path)
        if name == "native-command":
            command.add_argument("arguments", nargs=argparse.REMAINDER)
    for name in ("sign", "verify-signatures"):
        command = commands.add_parser(name)
        command.add_argument("--packages", required=True, type=Path)
        command.add_argument("--scratch", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if hasattr(args, "commit"):
            args.version = package_bridge.package_version(ROOT)
            args.commit = package_bridge.source_commit(root=ROOT, supplied=args.commit)
        if args.command == "release-assets":
            prepare_release_assets(args.packages, args.output)
        elif args.command == "package":
            verified_package(args.packages, args.target, version=args.version, commit=args.commit,
                             source_sha=source_provenance.canonical_source_digest(ROOT), clean=args.clean, write=True)
        elif args.command == "package-check":
            source_sha = source_provenance.canonical_source_digest(ROOT)
            for target in TARGETS:
                verified_package(args.packages, target, version=args.version, commit=args.commit,
                                 source_sha=source_sha, clean=args.clean)
        elif args.command == "reaperpkg":
            report = package_bridge.build_universal_reaperpkg(
                packages_dir=args.packages,
                output_dir=args.output,
                bridge_dir=ROOT / "bridge",
                version=args.version,
                targets=tuple(args.targets),
                source_commit_value=args.commit if args.clean else None,
                clean=args.clean,
            )
            write_json(args.output / f"mcp-reaper-v{args.version}.reaperpkg.json", report)
        elif args.command == "native-extract":
            extract_native_binary(args)
        elif args.command == "native-command":
            return run_native_command(args.evidence, args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments)
        elif args.command == "native-bind":
            bind_native(args)
        elif args.command == "native-success":
            mark_native_success(args.evidence)
        elif args.command == "native-inputs":
            collect_native_inputs(args.downloads, args.packages, version=args.version, commit=args.commit,
                                  clean=args.clean, output=args.output)
        elif args.command == "coverage-check":
            verify_coverage(args.bundle, args.packages, version=args.version, commit=args.commit, clean=args.clean,
                            trusted_contexts=args.trusted_contexts, trusted_release=args.trusted_release)
        elif args.command == "reapack":
            verify_reapack(args)
        elif args.command == "sign":
            sign_release(args.packages, args.scratch)
        elif args.command == "verify-signatures":
            verify_signatures(args.packages, args.scratch)
    except (VerificationError, package_bridge.PackageError, source_provenance.ProvenanceError,
            qualification.QualificationError, signing.CheckError, ValueError, KeyError, TypeError,
            OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"Release verification: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
