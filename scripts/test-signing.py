#!/usr/bin/env python3
"""Offline and native qualification tests for DIST-03 archive signing.

The offline suite creates an ephemeral OpenSSL (and, when available, minisign)
key in a temporary directory.  No repository key, notary profile or keychain
identity is read unless the operator explicitly runs ``--native-macos`` with
credentials configured for the macOS workflow.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SIGN = ROOT / "scripts/signing.py"
TARGET = "x86_64-unknown-linux-gnu"
APPLE_TARGET = "aarch64-apple-darwin"
CHECKSUM_PATH = re.compile(r"^[a-zA-Z0-9_-][a-zA-Z0-9._-]*(/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)*$")
CHECK_STATES = {"verified", "failed", "blocked", "untested"}


class TestFailure(AssertionError):
    pass


def run_cli(*arguments: str, env=None, timeout: int = 120) -> subprocess.CompletedProcess:
    # sign-package.sh is a bash shebang wrapper that execs this exact Python
    # entrypoint. Invoke the entrypoint directly so the offline suite does not
    # depend on a usable native bash or on shebang execution (WinError 193).
    return subprocess.run(
        [sys.executable, str(SIGN), *map(str, arguments)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
        env=env,
        check=False,
        timeout=timeout,
    )


def openssl(*arguments: str, binary: bool = False):
    result = subprocess.run(
        ["openssl", *map(str, arguments)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not binary,
        check=False,
    )
    if result.returncode != 0:
        raise TestFailure(
            "openssl failed: "
            + (result.stderr.decode() if binary else result.stderr).strip()
        )
    return result.stdout


def generate_openssl_key(directory: Path, name: str = "archive"):
    key = directory / f"{name}.key.pem"
    public = directory / f"{name}.pub.pem"
    openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", key)
    openssl("pkey", "-in", key, "-pubout", "-out", public)
    fingerprint = hashlib.sha256(
        openssl("pkey", "-pubin", "-in", public, "-outform", "DER", binary=True)
    ).hexdigest()
    return key, public, fingerprint


def create_archive(directory: Path, name: str = "mcp-reaper-x86_64-unknown-linux-gnu.tar.gz") -> Path:
    archive = directory / name
    payload = b"mcp-reaper fixture archive\n"
    with tarfile.open(archive, "w:gz") as bundle:
        info = tarfile.TarInfo("mcp-reaper/fixture.txt")
        info.size = len(payload)
        info.mode = 0o644
        bundle.addfile(info, io.BytesIO(payload))
    write_checksum(archive)
    return archive


def write_checksum(archive: Path) -> Path:
    path = archive.with_name(archive.name + ".sha256")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    # Keep the fixture portable: text-mode writes translate "\n" to CRLF on
    # Windows, and sha256sum then treats "\r" as part of the file name.
    path.write_text(f"{digest}  {archive.name}\n", encoding="utf-8", newline="\n")
    return path


def checksum_text(archive: Path) -> str:
    return archive.with_name(archive.name + ".sha256").read_text(encoding="utf-8")


def signature_for(archive: Path, backend: str = "openssl") -> Path:
    return archive.with_name(archive.name + (".sig" if backend == "openssl" else ".minisig"))


def parse_record(result: subprocess.CompletedProcess) -> dict:
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise TestFailure(
            f"command did not emit a JSON record: {error}\nstdout={result.stdout}\nstderr={result.stderr}"
        )


def record_file(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise TestFailure(f"record is not readable JSON: {error}")


def file_reference(path: Path, base: Path) -> dict:
    relative = os.path.relpath(path, base).replace(os.sep, "/")
    return {
        "path": relative,
        "bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def validate_check(check: dict, base: Path, name: str) -> None:
    if not isinstance(check, dict):
        raise TestFailure(f"{name}: check is not an object")
    if check.get("state") not in CHECK_STATES:
        raise TestFailure(f"{name}: invalid state {check.get('state')!r}")
    if not isinstance(check.get("reason"), str) or not 1 <= len(check["reason"]) <= 1024:
        raise TestFailure(f"{name}: reason is missing or too long")
    if check["state"] == "verified":
        for key in ("proof", "verified_utc", "identity"):
            if key not in check:
                raise TestFailure(f"{name}: verified check is missing {key}")
        proof = check["proof"]
        if not CHECKSUM_PATH.fullmatch(str(proof.get("path", ""))):
            raise TestFailure(f"{name}: proof path is not portable")
        proof_path = (base / proof["path"]).resolve()
        if not proof_path.is_file():
            raise TestFailure(f"{name}: proof file is missing")
        if proof.get("sha256") != hashlib.sha256(proof_path.read_bytes()).hexdigest():
            raise TestFailure(f"{name}: proof digest does not match")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", check["verified_utc"]):
            raise TestFailure(f"{name}: verified_utc is malformed")
    if check["state"] == "failed":
        proof = check.get("proof")
        if not isinstance(proof, dict):
            raise TestFailure(f"{name}: failed check has no proof")
        proof_path = (base / str(proof.get("path", ""))).resolve()
        if not proof_path.is_file():
            raise TestFailure(f"{name}: failed proof file is missing")


def validate_record(record: dict, target: str, base: Path) -> None:
    expected = {"schema_version", "target", "archive", "archive_signature", "macos"}
    if set(record) != expected:
        raise TestFailure(f"record keys are {sorted(record)}, expected {sorted(expected)}")
    if record["schema_version"] != 1 or record["target"] != target:
        raise TestFailure("record version or target is wrong")
    archive = record["archive"]
    if not CHECKSUM_PATH.fullmatch(str(archive.get("path", ""))):
        raise TestFailure("archive path is not portable")
    archive_path = (base / archive["path"]).resolve()
    if not archive_path.is_file():
        raise TestFailure("record archive does not resolve")
    if archive["sha256"] != hashlib.sha256(archive_path.read_bytes()).hexdigest():
        raise TestFailure("record archive digest does not match")
    validate_check(record["archive_signature"], base, "archive_signature")
    if target == APPLE_TARGET:
        if not isinstance(record["macos"], dict) or set(record["macos"]) != {
            "binary_signature", "notarization", "gatekeeper"
        }:
            raise TestFailure("apple record needs all three macOS checks")
        for name, check in record["macos"].items():
            validate_check(check, base, f"macos.{name}")
    elif record["macos"] != "not_applicable":
        raise TestFailure("non-Apple record must say macOS is not applicable")


def assert_no_key_material(text: str, private_key: Path, public_key: Path) -> None:
    key_text = private_key.read_text(encoding="utf-8")
    if key_text.strip() and key_text.strip() in text:
        raise TestFailure("private key material appeared in output")
    if "PRIVATE KEY" in text:
        raise TestFailure("a private key block appeared in output")
    if str(private_key) in text or str(public_key) in text:
        raise TestFailure("a key path appeared in output")
    if os.environ.get("MCP_REAPER_SIGNING_KEY_PASSPHRASE") and (
        os.environ["MCP_REAPER_SIGNING_KEY_PASSPHRASE"] in text
    ):
        raise TestFailure("the signing passphrase appeared in output")


def command_environment() -> dict:
    env = os.environ.copy()
    for name in (
        "MCP_REAPER_SIGNING_KEY_PASSPHRASE",
        "MCP_REAPER_NOTARY_PROFILE",
        "MCP_REAPER_NOTARY_KEY_PATH",
        "MCP_REAPER_NOTARY_KEY_ID",
        "MCP_REAPER_NOTARY_ISSUER_ID",
        "MCP_REAPER_MACOS_SIGN_IDENTITY",
        "MCP_REAPER_MACOS_KEYCHAIN",
        "MCP_REAPER_GATEKEEPER_ARTIFACT",
    ):
        env.pop(name, None)
    return env


def write_fake_tool(bin_dir: Path, name: str, marker: Path, exit_code: int) -> Path:
    """Create a callable fake tool for the current platform.

    A shebang script is not executable on Windows (CreateProcess returns
    WinError 193), so native fake tools are ``.cmd`` shims there.
    """
    if os.name == "nt":
        tool = bin_dir / f"{name}.cmd"
        tool.write_text(
            "@echo off\r\n"
            f'>>"{marker}" echo {name}\r\n'
            f"exit /b {exit_code}\r\n",
            encoding="utf-8",
        )
    else:
        tool = bin_dir / name
        tool.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' {name!r} >> {str(marker)!r}\n"
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        tool.chmod(0o755)
    return tool


def install_fake_macos_tools(directory: Path) -> Path:
    bin_dir = directory / "fake-macos-bin"
    bin_dir.mkdir()
    marker = directory / "macos-tool-was-called"
    for name in ("security", "codesign", "xcrun", "spctl", "ditto", "stapler"):
        write_fake_tool(bin_dir, name, marker, 1)
    return bin_dir


def test_openssl_round_trip(root: Path) -> None:
    working = root / "openssl-round-trip"
    working.mkdir()
    archive = create_archive(working)
    key, public, fingerprint = generate_openssl_key(working)
    original_archive = archive.read_bytes()
    original_checksum = checksum_text(archive)
    record_path = working / "signing.json"

    signed = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--record", record_path, env=command_environment(),
    )
    if signed.returncode != 0:
        raise TestFailure(f"sign failed: {signed.returncode}\n{signed.stdout}\n{signed.stderr}")
    record = parse_record(signed)
    validate_record(record, TARGET, working)
    if record["archive_signature"]["state"] != "verified":
        raise TestFailure("sign did not record a verified signature")
    if fingerprint not in record["archive_signature"]["identity"]:
        raise TestFailure("record identity does not contain the pinned fingerprint")
    signature = signature_for(archive)
    if not signature.is_file():
        raise TestFailure("sign did not create a detached signature")
    if archive.read_bytes() != original_archive:
        raise TestFailure("signing changed the archive bytes")
    if checksum_text(archive) != original_checksum:
        raise TestFailure("signing rewrote the existing SHA-256 file")
    if signature_for(archive).stat().st_mtime_ns < archive.stat().st_mtime_ns:
        raise TestFailure("signature predates the final archive")
    assert_no_key_material(signed.stdout + signed.stderr + record_path.read_text(), key, public)

    independent = subprocess.run(
        [
            "openssl", "dgst", "-sha256", "-verify", str(public),
            "-signature", str(signature), str(archive),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if independent.returncode != 0:
        raise TestFailure(f"independent OpenSSL verification failed: {independent.stderr}")

    verified = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "verify.json", env=command_environment(),
    )
    if verified.returncode != 0:
        raise TestFailure(f"verify failed: {verified.returncode}\n{verified.stdout}\n{verified.stderr}")
    verified_record = parse_record(verified)
    validate_record(verified_record, TARGET, working)
    if verified_record["archive_signature"]["state"] != "verified":
        raise TestFailure("verify did not record a verified signature")

    checker = shutil.which("sha256sum") or shutil.which("shasum")
    if checker:
        arguments = [checker, "-c", archive.name + ".sha256"]
        if Path(checker).name == "shasum":
            arguments[1:1] = ["-a", "256"]
        checked = subprocess.run(
            arguments, cwd=working, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        if checked.returncode != 0:
            raise TestFailure(f"existing SHA-256 file is not {Path(checker).name}-compatible: {checked.stderr}")
    print("ok - OpenSSL round trip, independent verify, unchanged final SHA-256")


def test_checksum_is_not_a_signature(root: Path) -> None:
    working = root / "checksum-only"
    working.mkdir()
    archive = create_archive(working)
    key, public, fingerprint = generate_openssl_key(working)
    record_path = working / "no-key.json"

    missing_key = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--record", record_path, env=command_environment(),
    )
    if missing_key.returncode != 3:
        raise TestFailure(f"signing without a key must be blocked, got {missing_key.returncode}")
    blocked = parse_record(missing_key)
    validate_record(blocked, TARGET, working)
    if blocked["archive_signature"]["state"] != "blocked":
        raise TestFailure("missing key did not produce a blocked state")
    if signature_for(archive).exists():
        raise TestFailure("signing without a key created a signature")

    missing_pin = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--record", working / "no-pin.json",
        env=command_environment(),
    )
    if missing_pin.returncode != 3:
        raise TestFailure(f"signing without a fingerprint must be blocked, got {missing_pin.returncode}")
    if parse_record(missing_pin)["archive_signature"]["state"] != "blocked":
        raise TestFailure("missing fingerprint did not produce a blocked state")
    if signature_for(archive).exists():
        raise TestFailure("signing without a fingerprint created a signature")

    no_signature = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "checksum-alone.json", env=command_environment(),
    )
    if no_signature.returncode != 3:
        raise TestFailure(f"checksum-only verification must be blocked, got {no_signature.returncode}")
    alone = parse_record(no_signature)
    validate_record(alone, TARGET, working)
    if alone["archive_signature"]["state"] != "blocked":
        raise TestFailure("a checksum alone was reported as a signature")
    if "not a signature" not in alone["archive_signature"]["reason"]:
        raise TestFailure("checksum-only reason does not distinguish a checksum from a signature")

    allowed = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--allow-blocked", "--record", working / "allowed-blocked.json", env=command_environment(),
    )
    if allowed.returncode != 0:
        raise TestFailure("--allow-blocked did not accept an explicitly blocked signing state")
    if parse_record(allowed)["archive_signature"]["state"] != "blocked":
        raise TestFailure("--allow-blocked changed the blocked record")
    print("ok - checksum-only and unconfigured keys stay blocked")


def test_tamper_and_wrong_signer(root: Path) -> None:
    working = root / "tamper"
    working.mkdir()
    archive = create_archive(working)
    key, public, fingerprint = generate_openssl_key(working, "first")
    signed = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--record", working / "signing.json", env=command_environment(),
    )
    if signed.returncode != 0:
        raise TestFailure(f"setup sign failed: {signed.stderr}")
    signature = signature_for(archive)

    # Tamper with the archive and update the checksum so only the detached
    # signature can detect the change.
    tampered = bytearray(archive.read_bytes())
    tampered[-1] ^= 0xFF
    archive.write_bytes(tampered)
    write_checksum(archive)
    result = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "tampered.json", env=command_environment(),
    )
    if result.returncode != 2:
        raise TestFailure(f"tampered archive must fail verification, got {result.returncode}")
    record = parse_record(result)
    validate_record(record, TARGET, working)
    if record["archive_signature"]["state"] != "failed":
        raise TestFailure("tampered archive was not recorded as failed")
    independent = subprocess.run(
        [
            "openssl", "dgst", "-sha256", "-verify", str(public),
            "-signature", str(signature), str(archive),
        ],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, check=False,
    )
    if independent.returncode == 0:
        raise TestFailure("independent OpenSSL verification accepted a tampered archive")

    # A correctly formed signature from another key is still an incorrect signer.
    wrong_directory = root / "wrong-signer"
    wrong_directory.mkdir()
    wrong_archive = create_archive(wrong_directory)
    wrong_key, wrong_public, wrong_fingerprint = generate_openssl_key(wrong_directory, "second")
    wrong_sign = run_cli(
        "sign", "--archive", wrong_archive, "--target", TARGET, "--backend", "openssl",
        "--key", wrong_key, "--public-key", wrong_public, "--fingerprint", wrong_fingerprint,
        "--record", wrong_directory / "signing.json", env=command_environment(),
    )
    if wrong_sign.returncode != 0:
        raise TestFailure(f"wrong-signer setup failed: {wrong_sign.stderr}")
    wrong_result = run_cli(
        "verify", "--archive", wrong_archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", wrong_directory / "verify.json", env=command_environment(),
    )
    if wrong_result.returncode != 2:
        raise TestFailure(f"wrong signer must fail, got {wrong_result.returncode}")
    wrong_record = parse_record(wrong_result)
    validate_record(wrong_record, TARGET, wrong_directory)
    if wrong_record["archive_signature"]["state"] != "failed":
        raise TestFailure("wrong signer was not recorded as failed")

    pin_mismatch = run_cli(
        "verify", "--archive", wrong_archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", wrong_fingerprint,
        "--record", wrong_directory / "pin-mismatch.json", env=command_environment(),
    )
    if pin_mismatch.returncode != 2:
        raise TestFailure(f"trust-root pin mismatch must fail, got {pin_mismatch.returncode}")
    if parse_record(pin_mismatch)["archive_signature"]["state"] != "failed":
        raise TestFailure("trust-root pin mismatch was not recorded as failed")

    unauthorized_key = run_cli(
        "sign", "--archive", wrong_archive, "--target", TARGET, "--backend", "openssl",
        "--key", wrong_key, "--public-key", public, "--fingerprint", fingerprint,
        "--force", "--record", wrong_directory / "wrong-key.json", env=command_environment(),
    )
    if unauthorized_key.returncode != 2:
        raise TestFailure(f"a key outside the pinned identity must not sign, got {unauthorized_key.returncode}")
    if parse_record(unauthorized_key)["archive_signature"]["state"] != "failed":
        raise TestFailure("unpinned private key was not recorded as failed")
    print("ok - tamper, wrong signer and wrong pinned key fail")


def test_final_byte_ordering(root: Path) -> None:
    working = root / "ordering"
    working.mkdir()
    archive = create_archive(working)
    key, public, fingerprint = generate_openssl_key(working)

    missing = archive.with_name(archive.name + ".sha256")
    missing.unlink()
    no_checksum = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--record", working / "unpackaged.json", env=command_environment(),
    )
    if no_checksum.returncode != 3:
        raise TestFailure(f"signing an unpackaged archive must be blocked, got {no_checksum.returncode}")
    if parse_record(no_checksum)["archive_signature"]["state"] != "blocked":
        raise TestFailure("missing final checksum did not block signing")
    if signature_for(archive).exists():
        raise TestFailure("signing without a final checksum created a signature")

    write_checksum(archive)
    mismatch = archive.with_name(archive.name + ".sha256")
    mismatch.write_text("0" * 64 + f"  {archive.name}\n", encoding="utf-8")
    bad_checksum = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--record", working / "mismatch.json", env=command_environment(),
    )
    if bad_checksum.returncode != 2:
        raise TestFailure(f"a stale final checksum must fail signing, got {bad_checksum.returncode}")
    if parse_record(bad_checksum)["archive_signature"]["state"] != "failed":
        raise TestFailure("stale checksum was not recorded as failed")
    if signature_for(archive).exists():
        raise TestFailure("stale checksum created a signature")

    write_checksum(archive)
    original = archive.read_bytes()
    first = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--record", working / "first.json", env=command_environment(),
    )
    if first.returncode != 0:
        raise TestFailure(f"first signature failed: {first.stderr}")
    existing_signature = signature_for(archive).read_bytes()
    if archive.read_bytes() != original:
        raise TestFailure("signing changed the final archive bytes")
    checksum_file = archive.with_name(archive.name + ".sha256")
    good_checksum = checksum_file.read_text(encoding="utf-8")
    checksum_file.write_text("0" * 64 + f"  {archive.name}\n", encoding="utf-8")
    stale = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "stale-final.json", env=command_environment(),
    )
    if stale.returncode != 2:
        raise TestFailure(f"a stale final SHA-256 file must fail verification, got {stale.returncode}")
    if parse_record(stale)["archive_signature"]["state"] != "failed":
        raise TestFailure("stale final SHA-256 was not recorded as failed")
    checksum_file.write_text(good_checksum, encoding="utf-8")
    restored = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "restored-final.json", env=command_environment(),
    )
    if restored.returncode != 0:
        raise TestFailure(f"restoring the existing SHA-256 file did not restore verification: {restored.stderr}")
    second = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--record", working / "second.json", env=command_environment(),
    )
    if second.returncode != 2:
        raise TestFailure(f"replacing an existing signature without --force must fail, got {second.returncode}")
    if signature_for(archive).read_bytes() != existing_signature:
        raise TestFailure("a refused replacement changed the existing signature")
    print("ok - signing follows final archive bytes and preserves the existing SHA-256 file")


def test_macos_blocked_states(root: Path) -> None:
    working = root / "macos-blocked"
    working.mkdir()
    archive = create_archive(working)
    bin_dir = install_fake_macos_tools(working)
    marker = working / "macos-tool-was-called"
    env = command_environment()
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")

    preflight = run_cli(
        "preflight", "--archive", archive, "--target", APPLE_TARGET,
        "--record", working / "preflight.json", env=env,
    )
    if preflight.returncode != 3:
        raise TestFailure(f"macOS preflight without credentials must be blocked, got {preflight.returncode}")
    preflight_record = parse_record(preflight)
    validate_record(preflight_record, APPLE_TARGET, working)
    checks = preflight_record["macos"]
    if {check["state"] for check in checks.values()} != {"blocked"}:
        raise TestFailure(f"macOS checks were not all blocked: {checks}")
    if marker.exists():
        raise TestFailure("macOS preflight accessed sign/notary tools without user configuration")

    blocked_sign = run_cli(
        "sign", "--archive", archive, "--target", APPLE_TARGET, "--backend", "openssl",
        "--allow-blocked", "--record", working / "blocked-sign.json", env=env,
    )
    if blocked_sign.returncode != 0:
        raise TestFailure(f"blocked macOS signing record failed: {blocked_sign.returncode}")
    blocked_record = parse_record(blocked_sign)
    validate_record(blocked_record, APPLE_TARGET, working)
    if blocked_record["archive_signature"]["state"] != "blocked":
        raise TestFailure("macOS signing without a key was not blocked")
    if marker.exists():
        raise TestFailure("signing without configured credentials accessed macOS key tools")

    macos = run_cli(
        "macos", "--executable", archive, "--allow-blocked",
        "--record", working / "macos.json", env=env,
    )
    if macos.returncode != 0:
        raise TestFailure(f"blocked macOS workflow failed: {macos.returncode}\n{macos.stderr}")
    fragment = parse_record(macos)
    if not all(check["state"] == "blocked" for check in fragment["macos"].values()):
        raise TestFailure("macOS workflow did not retain all blocked checks")
    if marker.exists():
        raise TestFailure("macOS workflow accessed tools without configured credentials")

    # A gatekeeper-only pass must also require explicit fresh-machine
    # attestation before it calls spctl.
    gatekeeper_bin = working / "fake-gatekeeper-bin"
    gatekeeper_bin.mkdir()
    gatekeeper_marker = working / "spctl-was-called"
    write_fake_tool(gatekeeper_bin, "spctl", gatekeeper_marker, 0)
    gatekeeper_env = command_environment()
    gatekeeper_env["PATH"] = str(gatekeeper_bin) + os.pathsep + gatekeeper_env.get("PATH", "")
    blocked_gatekeeper = run_cli(
        "macos-gatekeeper", "--artifact", archive,
        "--record", working / "gatekeeper-blocked.json", env=gatekeeper_env,
    )
    if blocked_gatekeeper.returncode != 3:
        raise TestFailure(f"Gatekeeper without fresh-machine attestation must be blocked, got {blocked_gatekeeper.returncode}")
    if gatekeeper_marker.exists():
        raise TestFailure("Gatekeeper ran without fresh-machine attestation")
    if sys.platform != "darwin":
        # spctl execution is a native macOS qualification.  On other hosts the
        # production guard must fail closed before it ever probes the tool.
        host_guard = run_cli(
            "macos-gatekeeper", "--artifact", archive, "--fresh-machine",
            "--record", working / "gatekeeper-host-blocked.json", env=gatekeeper_env,
        )
        if host_guard.returncode != 3:
            raise TestFailure(f"non-macOS host must block Gatekeeper, got {host_guard.returncode}")
        host_fragment = parse_record(host_guard)
        if host_fragment["macos"]["gatekeeper"]["state"] != "blocked":
            raise TestFailure("non-macOS Gatekeeper guard did not stay blocked")
        if gatekeeper_marker.exists():
            raise TestFailure("non-macOS Gatekeeper guard ran spctl anyway")
        print("skip - native spctl execution requires macOS; fail-closed host guard verified")
        return
    accepted_gatekeeper = run_cli(
        "macos-gatekeeper", "--artifact", archive, "--fresh-machine",
        "--record", working / "gatekeeper.json", env=gatekeeper_env,
    )
    if accepted_gatekeeper.returncode != 0:
        raise TestFailure(f"Gatekeeper-only workflow failed: {accepted_gatekeeper.returncode}\n{accepted_gatekeeper.stderr}")
    gatekeeper_fragment = parse_record(accepted_gatekeeper)
    if gatekeeper_fragment["macos"]["gatekeeper"]["state"] != "verified":
        raise TestFailure("Gatekeeper-only workflow did not record a verified assessment")
    validate_check(gatekeeper_fragment["macos"]["gatekeeper"], working, "gatekeeper")
    if not gatekeeper_marker.exists():
        raise TestFailure("Gatekeeper-only workflow did not call spctl after attestation")
    print("ok - macOS credentials absent gives explicit blocked states without key access")


def test_macos_state_merge(root: Path) -> None:
    working = root / "macos-merge"
    working.mkdir()
    archive = create_archive(working, "mcp-reaper-aarch64-apple-darwin.tar.gz")
    key, public, fingerprint = generate_openssl_key(working)
    state = working / "macos-state.json"
    state.write_text(json.dumps({
        "schema_version": 1,
        "kind": "macos_signing_state",
        "macos": {
            "binary_signature": {"state": "blocked", "reason": "no Developer ID on this fixture"},
            "notarization": {"state": "blocked", "reason": "no notary credentials on this fixture"},
            "gatekeeper": {"state": "blocked", "reason": "no fresh macOS machine on this fixture"},
        },
    }), encoding="utf-8")
    result = run_cli(
        "sign", "--archive", archive, "--target", APPLE_TARGET, "--backend", "openssl",
        "--key", key, "--public-key", public, "--fingerprint", fingerprint,
        "--macos-state", state, "--record", working / "signing.json", env=command_environment(),
    )
    if result.returncode != 0:
        raise TestFailure(f"macOS state merge failed: {result.returncode}\n{result.stderr}")
    record = parse_record(result)
    validate_record(record, APPLE_TARGET, working)
    if record["macos"]["notarization"]["reason"] != "no notary credentials on this fixture":
        raise TestFailure("macOS state was not merged into the signing record")
    print("ok - pre-packaging macOS state merges into the final signing record")


def minisign_fingerprint(public: Path) -> str:
    lines = [
        line.strip() for line in public.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("untrusted comment:")
    ]
    if len(lines) != 1:
        raise TestFailure("unexpected minisign public key file")
    raw = base64.b64decode(lines[0], validate=True)
    return hashlib.sha256(raw).hexdigest()


def test_minisign_if_available(root: Path) -> None:
    if not shutil.which("minisign"):
        print("skip - minisign is not installed; OpenSSL exercises the backend contract")
        return
    working = root / "minisign"
    working.mkdir()
    archive = create_archive(working)
    secret = working / "archive.minisign.key"
    public = working / "archive.minisign.pub"
    generated = subprocess.run(
        ["minisign", "-G", "-p", str(public), "-s", str(secret), "-W"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, check=False,
    )
    if generated.returncode != 0:
        raise TestFailure(f"ephemeral minisign key generation failed: {generated.stderr}")
    fingerprint = minisign_fingerprint(public)
    signed = run_cli(
        "sign", "--archive", archive, "--target", TARGET, "--backend", "minisign",
        "--key", secret, "--public-key", public, "--fingerprint", fingerprint,
        "--record", working / "signing.json", env=command_environment(),
    )
    if signed.returncode != 0:
        raise TestFailure(f"minisign signing failed: {signed.returncode}\n{signed.stderr}")
    if parse_record(signed)["archive_signature"]["state"] != "verified":
        raise TestFailure("minisign sign did not record a verified signature")
    verified = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "minisign",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "verify.json", env=command_environment(),
    )
    if verified.returncode != 0:
        raise TestFailure(f"minisign verification failed: {verified.returncode}\n{verified.stderr}")
    tampered = bytearray(archive.read_bytes())
    tampered[-1] ^= 0xFF
    archive.write_bytes(tampered)
    write_checksum(archive)
    rejected = run_cli(
        "verify", "--archive", archive, "--target", TARGET, "--backend", "minisign",
        "--trust-root", public, "--fingerprint", fingerprint,
        "--record", working / "tampered.json", env=command_environment(),
    )
    if rejected.returncode != 2:
        raise TestFailure(f"minisign accepted a tampered archive, got {rejected.returncode}")
    print("ok - ephemeral minisign round trip and tamper rejection")


def test_no_repository_secrets() -> None:
    candidates = [
        ROOT / "scripts/sign-package.sh",
        ROOT / "scripts/signing.py",
        ROOT / "scripts/test-signing.py",
    ]
    marker = "-----BEGIN " + "PRIVATE KEY-----"
    for path in candidates:
        text = path.read_text(encoding="utf-8")
        if marker in text:
            raise TestFailure(f"a private key block is checked in at {path}")
    print("ok - no repository key material in signing sources")


def native_release_prerequisite(scratch: Path) -> str | None:
    if not shutil.which("git"):
        return "git is unavailable"
    bash = shutil.which("bash")
    if not bash:
        return "bash is unavailable"
    try:
        launch = subprocess.run(
            [bash, "-e", "-c", "set -- fixture; test \"$1\" = fixture"],
            cwd=scratch, capture_output=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"bash could not run: {error}"
    if launch.returncode:
        return f"bash could not run (exit {launch.returncode})"

    packages = scratch / "packages"
    packages.mkdir()
    link = scratch / "packages-link"
    tool = scratch / "fixture-tool"
    try:
        link.symlink_to(packages, target_is_directory=True)
        tool.write_bytes(b"#!/bin/sh\nexit 0\n")
        tool.chmod(0o700)
        # The simulated workflow executes shell wrappers both from bash and
        # from a Python subprocess. Some shells cannot provide the latter.
        shell_tool = subprocess.run(
            [bash, "-e", "-c", "test -d packages-link; exec ./fixture-tool"],
            cwd=scratch, capture_output=True, timeout=5,
        )
        if shell_tool.returncode:
            return f"bash could not use the symlink and shell wrapper (exit {shell_tool.returncode})"
        python_tool = subprocess.run([tool], cwd=scratch, capture_output=True, timeout=5)
        if python_tool.returncode:
            return f"Python could not run the shell wrapper (exit {python_tool.returncode})"
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"directory symlinks or executable shell wrappers are unavailable: {error}"
    return None


def run_offline() -> int:
    tests = [
        test_openssl_round_trip,
        test_checksum_is_not_a_signature,
        test_tamper_and_wrong_signer,
        test_final_byte_ordering,
        test_macos_blocked_states,
        test_macos_state_merge,
        test_minisign_if_available,
    ]
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-signing-test-") as temporary:
        root = Path(temporary)
        for test in tests:
            test(root)
    spec = importlib.util.spec_from_file_location(
        "test_release_verification", ROOT / "scripts/test-release-verification.py")
    release_tests = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release_tests)
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-release-prereq-") as directory:
        missing = native_release_prerequisite(Path(directory))
    if missing is None:
        release_tests.run_offline(generate_openssl_key)
    else:
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-release-portable-") as temporary:
            root = Path(temporary)
            for name, test in (
                    ("package", release_tests.test_package_all_targets),
                    ("reaperpkg", release_tests.test_reaperpkg_workflow),
                    ("signing", lambda scratch: release_tests.test_workflow_signing(
                        scratch, generate_openssl_key)),
                    ("downloads", release_tests.test_release_downloads)):
                scratch = root / name
                scratch.mkdir()
                test(scratch)
        print(f"skip - simulated release native workflow: {missing}")
    test_no_repository_secrets()
    if missing is None:
        print("test-signing: offline checks passed")
    else:
        print("test-signing: portable offline checks passed; simulated release native workflow skipped")
    return 0


def run_native(options: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-native-signing-") as temporary:
        root = Path(temporary)
        archive = create_archive(root, "mcp-reaper-aarch64-apple-darwin.tar.gz")
        preflight = run_cli(
            "preflight", "--archive", archive, "--target", APPLE_TARGET,
            "--record", root / "preflight.json",
        )
        record = parse_record(preflight)
        blocked = {
            name: check["reason"]
            for name, check in record.get("macos", {}).items()
            if check["state"] == "blocked"
        } if isinstance(record.get("macos"), dict) else {"macos": "not a macOS record"}
        unavailable = {
            name: reason
            for name, reason in blocked.items()
            if name in {"binary_signature", "notarization"}
        }
        if unavailable:
            print("BLOCKED: native macOS signing credentials or machine unavailable")
            for name, reason in blocked.items():
                print(f"  {name}: {reason}")
            # A blocked qualification is an explicit outcome, not a test failure.
            return 0
        if not options.executable:
            print("BLOCKED: credentials exist but --executable was not supplied for the native workflow")
            for name, reason in blocked.items():
                print(f"  {name}: {reason}")
            return 0
        arguments = [
            "macos", "--executable", options.executable,
            "--record", options.record or str(root / "macos.json"),
            "--allow-blocked",
        ]
        if options.container:
            arguments.extend(["--container", options.container])
        if options.gatekeeper_artifact:
            arguments.extend(["--gatekeeper-artifact", options.gatekeeper_artifact])
        if options.fresh_machine:
            arguments.append("--fresh-machine")
        if options.staple:
            arguments.append("--staple")
        macos = run_cli(*arguments)
        sys.stdout.write(macos.stdout)
        sys.stderr.write(macos.stderr)
        if macos.returncode == 3:
            print("BLOCKED: native macOS workflow retained a blocked check")
            return 0
        return macos.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-macos", action="store_true",
                        help="run the credentialed macOS workflow or report an explicit blocked state")
    parser.add_argument("--executable", help="macOS executable for the native workflow")
    parser.add_argument("--container", help="notary-supported upload container")
    parser.add_argument("--gatekeeper-artifact", help="distributed artifact for Gatekeeper assessment")
    parser.add_argument("--fresh-machine", action="store_true",
                        help="operator attests the Gatekeeper host is fresh")
    parser.add_argument("--staple", action="store_true",
                        help="staple and validate a dmg/pkg notary ticket")
    parser.add_argument("--record", help="write the macOS workflow fragment here")
    options = parser.parse_args()
    if options.native_macos:
        try:
            return run_native(options)
        except TestFailure as error:
            sys.stderr.write(f"test-signing: {error}\n")
            return 2
    try:
        return run_offline()
    except TestFailure as error:
        sys.stderr.write(f"test-signing: {error}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
