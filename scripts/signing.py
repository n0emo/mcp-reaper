#!/usr/bin/env python3
"""Detached archive signing, verification and macOS qualification for DIST-03.

The command is deliberately explicit.  It never discovers a signing key, a
notary profile or a trust root on its own: every key, public key and trust
root must be named on the command line or in a documented environment
variable.  A signature is only produced when the configured public identity
matches the pinned SHA-256 fingerprint of the trust root.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple


SCHEMA_VERSION = 1
TARGETS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
)
APPLE_TARGET = "aarch64-apple-darwin"
APPLE_TARGETS = ("aarch64-apple-darwin", "x86_64-apple-darwin")

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_FAILED = 2
EXIT_BLOCKED = 3

PATH_PATTERN = re.compile(r"^[a-zA-Z0-9_-][a-zA-Z0-9._-]*(/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)*$")
CHECKSUM_PATTERN = re.compile(r"^([0-9a-fA-F]{64})[ \t]+[*]?(.+)$")
FINGERPRINT_PATTERN = re.compile(r"^(?:sha256:)?([0-9a-fA-F]{64})$")
UTC_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-([0-2][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z$")

SIGNATURE_SUFFIX = {
    "openssl": ".sig",
    "minisign": ".minisig",
}

PASSPHRASE_ENV = "MCP_REAPER_SIGNING_KEY_PASSPHRASE"
NOTARY_PROFILE_ENV = "MCP_REAPER_NOTARY_PROFILE"
NOTARY_KEY_ENV = "MCP_REAPER_NOTARY_KEY_PATH"
NOTARY_KEY_ID_ENV = "MCP_REAPER_NOTARY_KEY_ID"
NOTARY_ISSUER_ENV = "MCP_REAPER_NOTARY_ISSUER_ID"
MACOS_IDENTITY_ENV = "MCP_REAPER_MACOS_SIGN_IDENTITY"
MACOS_KEYCHAIN_ENV = "MCP_REAPER_MACOS_KEYCHAIN"
GATEKEEPER_ARTIFACT_ENV = "MCP_REAPER_GATEKEEPER_ARTIFACT"


class CheckError(Exception):
    """A signing or verification outcome that belongs in a record."""

    state = "failed"

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Failed(CheckError):
    state = "failed"


class Blocked(CheckError):
    state = "blocked"


class Usage(CheckError):
    state = "blocked"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_fingerprint(value: str) -> str:
    match = FINGERPRINT_PATTERN.fullmatch(value.strip())
    if not match:
        raise Usage("fingerprint must be a 64-digit SHA-256 value, optionally prefixed with sha256:")
    return match.group(1).lower()


def trim_reason(reason: str) -> str:
    clean = " ".join(str(reason).split())
    return clean[:1024] if clean else "unspecified"


def scrub(text: str, redactions: Iterable[object] = ()) -> str:
    """Remove operator paths, credentials and key blocks from output."""

    value = str(text)
    for secret in redactions:
        if not secret:
            continue
        marker = str(secret)
        if marker:
            value = value.replace(marker, "<redacted>")
    home = ""
    try:
        home = str(Path.home())
    except RuntimeError:
        # A deliberately minimal subprocess environment may omit HOME /
        # USERPROFILE; there is then no operator home path to redact.
        home = ""
    if home and home != "/":
        value = value.replace(home, "~")
    value = re.sub(
        r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----",
        "<redacted-key-material>",
        value,
        flags=re.DOTALL,
    )
    return value


def resolve_file(value: str, what: str) -> Path:
    path = Path(value).expanduser()
    if not path.exists():
        raise Usage(f"{what} does not exist: {path.name}")
    if not path.is_file():
        raise Usage(f"{what} is not a regular file: {path.name}")
    return path.resolve()


def record_base(record: Optional[str], archive: Path) -> Path:
    if record and record != "-":
        base = Path(record).expanduser().resolve().parent
        base.mkdir(parents=True, exist_ok=True)
        return base
    return archive.parent


def file_ref(path: Path, base: Path) -> Dict[str, Any]:
    relative = relative_to_base(path, base)
    return {
        "path": relative,
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def relative_to_base(path: Path, base: Path) -> str:
    try:
        relative = os.path.relpath(path.resolve(), base.resolve())
    except ValueError as error:
        raise Usage(f"cannot express {path.name} relative to the record directory: {error}")
    if relative == ".." or relative.startswith(".." + os.sep) or os.path.isabs(relative):
        raise Usage(f"{path.name} is outside the record directory")
    relative = relative.replace(os.sep, "/")
    if not PATH_PATTERN.fullmatch(relative):
        raise Usage(f"record path is not portable: {relative}")
    return relative


def write_proof(
    base: Path,
    stem: str,
    content: str,
    redactions: Iterable[object] = (),
) -> Dict[str, Any]:
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip(".-") or "signing"
    path = base / f"{safe_stem}.log"
    text = scrub(content, redactions)
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o644)
    except OSError:
        pass
    return file_ref(path, base)


def check_blocked(reason: str) -> Dict[str, str]:
    return {"state": "blocked", "reason": trim_reason(reason)}


def check_untested(reason: str) -> Dict[str, str]:
    return {"state": "untested", "reason": trim_reason(reason)}


def check_verified(reason: str, identity: str, proof: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "state": "verified",
        "reason": trim_reason(reason),
        "verified_utc": utc_now(),
        "identity": trim_reason(identity)[:256],
        "proof": proof,
    }


def check_failed(reason: str, proof: Dict[str, Any]) -> Dict[str, Any]:
    return {"state": "failed", "reason": trim_reason(reason), "proof": proof}


def apply_archive_check(record: Dict[str, Any], check: Dict[str, Any]) -> None:
    record["archive_signature"] = check


def base_record(target: str, archive: Path, base: Path) -> Dict[str, Any]:
    if target not in TARGETS:
        raise Usage(f"unsupported target: {target}")
    return {
        "schema_version": SCHEMA_VERSION,
        "target": target,
        "archive": file_ref(archive, base),
        "archive_signature": check_untested("archive signature was not evaluated"),
        "macos": "not_applicable" if target not in APPLE_TARGETS else {
            "binary_signature": check_blocked("macOS qualification was not run"),
            "notarization": check_blocked("macOS qualification was not run"),
            "gatekeeper": check_blocked("macOS qualification was not run"),
        },
    }


def tool_environment() -> dict:
    """Return an environment that native crypto tools can actually use.

    Harnesses sometimes invoke this CLI with a deliberately minimal
    environment.  Windows OpenSSL cannot seed its DRBG without ``SystemRoot``
    (the error is "entropy source strength too weak"), so restore the system
    directory from the OS rather than inheriting a broken child environment.
    """
    env = os.environ.copy()
    if os.name == "nt" and not env.get("SystemRoot"):
        try:
            import ctypes

            buffer = ctypes.create_unicode_buffer(260)
            if ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer)):
                env["SystemRoot"] = buffer.value
                env.setdefault("WINDIR", buffer.value)
                drive, _ = os.path.splitdrive(buffer.value)
                if drive:
                    env.setdefault("SystemDrive", drive + "\\")
        except (AttributeError, OSError):
            pass
    return env


def run_tool(
    command: Sequence[str],
    *,
    timeout: int = 300,
    text: bool = True,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
            text=text,
            encoding="utf-8" if text else None,
            env=tool_environment(),
        )
    except FileNotFoundError:
        raise Blocked(f"{command[0]} is not installed")
    except subprocess.TimeoutExpired:
        raise Blocked(f"{command[0]} did not finish within {timeout} seconds")


def openssl_command() -> str:
    executable = shutil.which("openssl")
    if not executable:
        raise Blocked("OpenSSL is not installed")
    return executable


def minisign_command() -> str:
    executable = shutil.which("minisign")
    if not executable:
        raise Blocked("minisign is not installed")
    return executable


def platform_tool_command(name: str) -> str:
    """Resolve a platform tool once so native command shims are usable.

    On Windows ``CreateProcess`` only appends ``.exe`` to an extensionless
    name, so a ``.cmd`` fixture (or wrapper) must be resolved by ``which``
    before it is handed to ``subprocess``.
    """
    executable = shutil.which(name)
    if not executable:
        raise Blocked(f"{name} is not installed")
    return executable


def is_certificate(path: Path) -> bool:
    head = path.read_bytes()[:4096]
    return b"-----BEGIN CERTIFICATE-----" in head


def openssl_public_pem(path: Path, scratch: Path) -> Path:
    """Return a PEM public key, also accepting an X.509 certificate."""

    if not is_certificate(path):
        return path
    output = scratch / "trust-root-public.pem"
    result = run_tool([openssl_command(), "x509", "-in", str(path), "-pubkey", "-noout"])
    if result.returncode != 0:
        raise Failed("the trust root certificate has no readable public key")
    output.write_text(result.stdout, encoding="utf-8")
    return output


def openssl_public_der(public_key: Path, scratch: Path) -> bytes:
    pem = openssl_public_pem(public_key, scratch)
    result = run_tool(
        [openssl_command(), "pkey", "-pubin", "-in", str(pem), "-outform", "DER"],
        text=False,
    )
    if result.returncode != 0:
        raise Failed("the trust root is not a readable OpenSSL public key")
    return result.stdout


def openssl_private_der(private_key: Path) -> bytes:
    command = [openssl_command(), "pkey", "-in", str(private_key)]
    if os.environ.get(PASSPHRASE_ENV):
        command.extend(["-passin", f"env:{PASSPHRASE_ENV}"])
    command.extend(["-pubout", "-outform", "DER"])
    result = run_tool(command, text=False)
    if result.returncode != 0:
        raise Blocked("the configured private key could not be read; check the key and passphrase")
    return result.stdout


def minisign_public_raw(path: Path) -> Tuple[bytes, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Failed("the minisign trust root is not readable UTF-8 text")
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("untrusted comment:")
    ]
    if len(lines) != 1:
        raise Failed("the minisign trust root must contain one public-key line")
    try:
        raw = base64.b64decode(lines[0], validate=True)
    except (ValueError, binascii.Error):
        raise Failed("the minisign trust root is not valid base64")
    # minisign public keys are 2 algorithm bytes, an 8-byte key id and 32 key bytes.
    if len(raw) != 42:
        raise Failed("the minisign trust root has an unexpected length")
    return raw, raw[2:10].hex().upper()


def trust_fingerprint(backend: str, trust_root: Path, scratch: Path) -> Tuple[str, str]:
    if backend == "openssl":
        return sha256_bytes(openssl_public_der(trust_root, scratch)), ""
    if backend == "minisign":
        raw, key_id = minisign_public_raw(trust_root)
        return sha256_bytes(raw), key_id
    raise Usage(f"unsupported signing backend: {backend}")


def identity_for(backend: str, fingerprint: str, key_id: str = "") -> str:
    if backend == "minisign" and key_id:
        return f"minisign:{key_id}:sha256:{fingerprint}"
    return f"{backend}:sha256:{fingerprint}"


def signature_path(archive: Path, backend: str, explicit: Optional[str]) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    return archive.with_name(archive.name + SIGNATURE_SUFFIX[backend])


def read_checksum(path: Path, archive: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Failed("the SHA-256 file is not readable UTF-8 text")
    digest: Optional[str] = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = CHECKSUM_PATTERN.fullmatch(line)
        if not match:
            raise Failed("the SHA-256 file is malformed")
        name = match.group(2).strip()
        if Path(name).name != archive.name:
            continue
        candidate = match.group(1).lower()
        if digest is not None and digest != candidate:
            raise Failed("the SHA-256 file contains conflicting entries for the archive")
        digest = candidate
    if digest is None:
        raise Failed("the SHA-256 file has no entry for the archive")
    return digest


def verify_checksum(archive: Path, checksum: Optional[str], no_checksum: bool) -> Optional[Path]:
    """Verify the existing final SHA-256 file without rewriting it."""

    if no_checksum:
        return None
    path = Path(checksum).expanduser() if checksum else archive.with_name(archive.name + ".sha256")
    if not path.exists():
        raise Blocked("the final archive has no SHA-256 file; package the final bytes before signing")
    if not path.is_file():
        raise Failed("the SHA-256 path is not a regular file")
    expected = read_checksum(path, archive)
    actual = sha256_file(archive)
    if expected != actual:
        raise Failed("the archive bytes do not match the existing SHA-256 file")
    return path.resolve()


def validate_public_key(
    backend: str,
    public_key: Path,
    fingerprint: str,
    scratch: Path,
) -> Tuple[str, str]:
    actual, key_id = trust_fingerprint(backend, public_key, scratch)
    if actual != fingerprint:
        raise Failed("the configured public key does not match the pinned trust-root fingerprint")
    return actual, key_id


def validate_private_key(backend: str, private_key: Path, fingerprint: str, scratch: Path) -> None:
    if backend != "openssl":
        return
    actual = sha256_bytes(openssl_private_der(private_key))
    if actual != fingerprint:
        raise Failed("the configured private key does not match the pinned trust-root fingerprint")


def backend_sign(
    backend: str,
    archive: Path,
    private_key: Path,
    output: Path,
) -> None:
    if backend == "openssl":
        command = [
            openssl_command(),
            "dgst",
            "-sha256",
            "-sign",
            str(private_key),
        ]
        if os.environ.get(PASSPHRASE_ENV):
            command.extend(["-passin", f"env:{PASSPHRASE_ENV}"])
        command.extend(["-out", str(output), str(archive)])
        result = run_tool(command)
        if result.returncode != 0:
            raise Blocked("OpenSSL could not produce a detached signature from the configured key")
        return
    if backend == "minisign":
        result = run_tool(
            [minisign_command(), "-S", "-s", str(private_key), "-m", str(archive), "-x", str(output)]
        )
        if result.returncode != 0:
            raise Blocked("minisign could not produce a detached signature from the configured key")
        return
    raise Usage(f"unsupported signing backend: {backend}")


def backend_verify(
    backend: str,
    archive: Path,
    trust_root: Path,
    signature: Path,
    scratch: Path,
) -> Tuple[bool, str]:
    if backend == "openssl":
        public = openssl_public_pem(trust_root, scratch)
        result = run_tool(
            [
                openssl_command(),
                "dgst",
                "-sha256",
                "-verify",
                str(public),
                "-signature",
                str(signature),
                str(archive),
            ]
        )
        return result.returncode == 0, scrub((result.stderr or "") + (result.stdout or ""))
    if backend == "minisign":
        result = run_tool(
            [
                minisign_command(),
                "-V",
                "-p",
                str(trust_root),
                "-m",
                str(archive),
                "-x",
                str(signature),
            ]
        )
        return result.returncode == 0, scrub((result.stderr or "") + (result.stdout or ""))
    raise Usage(f"unsupported signing backend: {backend}")


# ---------------------------------------------------------------------------
# macOS qualification


def macos_identity(args: argparse.Namespace) -> Optional[str]:
    return getattr(args, "identity", None) or os.environ.get(MACOS_IDENTITY_ENV) or None


def notary_profile(args: argparse.Namespace) -> Optional[str]:
    return getattr(args, "notary_profile", None) or os.environ.get(NOTARY_PROFILE_ENV) or None


def notary_api_key(args: argparse.Namespace) -> Optional[Tuple[Path, str, str]]:
    key = getattr(args, "notary_key", None) or os.environ.get(NOTARY_KEY_ENV)
    key_id = getattr(args, "notary_key_id", None) or os.environ.get(NOTARY_KEY_ID_ENV)
    issuer = getattr(args, "notary_issuer", None) or os.environ.get(NOTARY_ISSUER_ENV)
    if not key or not key_id or not issuer:
        return None
    return Path(key).expanduser(), key_id, issuer


def gatekeeper_artifact(args: argparse.Namespace) -> Optional[Path]:
    value = getattr(args, "gatekeeper_artifact", None) or os.environ.get(GATEKEEPER_ARTIFACT_ENV)
    return Path(value).expanduser() if value else None


def macos_preflight(args: argparse.Namespace) -> Dict[str, Dict[str, str]]:
    """Check readiness without touching credentials unless the user configured them."""

    blocked_platform = check_blocked("a native macOS runner is required")
    if platform.system() != "Darwin":
        return {
            "binary_signature": blocked_platform,
            "notarization": blocked_platform,
            "gatekeeper": blocked_platform,
        }

    identity = macos_identity(args)
    profile = notary_profile(args)
    api_key = notary_api_key(args)
    artifact = gatekeeper_artifact(args)

    if not identity:
        binary = check_blocked("Developer ID Application identity is not configured")
    elif not shutil.which("codesign") or not shutil.which("security"):
        binary = check_blocked("codesign or security is unavailable on this macOS runner")
    else:
        # Keychain access is only attempted when the operator explicitly
        # configured an identity.  A missing default identity is not guessed.
        result = run_tool(["security", "find-identity", "-v", "-p", "codesigning"], timeout=60)
        listing = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            binary = check_blocked("the macOS keychain could not be queried")
        elif identity not in listing:
            binary = check_blocked("the configured Developer ID Application identity is not available")
        else:
            binary = check_untested("Developer ID identity is available; run the macos workflow")

    if not profile and not api_key:
        notarization = check_blocked("Apple notary credentials are not configured")
    elif not shutil.which("xcrun"):
        notarization = check_blocked("xcrun is unavailable on this macOS runner")
    elif api_key and not api_key[0].is_file():
        notarization = check_blocked("the configured notary API key file is not available")
    else:
        notarization = check_untested("notary credentials are configured; no submission was performed")

    if not artifact:
        gatekeeper = check_blocked("Gatekeeper requires the distributed artifact on a fresh machine")
    elif not artifact.is_file():
        gatekeeper = check_blocked("the Gatekeeper artifact is not available")
    elif not getattr(args, "fresh_machine", False):
        gatekeeper = check_blocked("Gatekeeper assessment requires explicit fresh-machine attestation")
    elif not shutil.which("spctl"):
        gatekeeper = check_blocked("spctl is unavailable on this macOS runner")
    else:
        gatekeeper = check_untested("fresh-machine Gatekeeper assessment was not performed")

    return {
        "binary_signature": binary,
        "notarization": notarization,
        "gatekeeper": gatekeeper,
    }


def read_macos_state(path: Path, base: Path) -> Dict[str, Dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise Failed("the macOS signing state is not readable JSON")
    macos = value.get("macos", value)
    if not isinstance(macos, dict) or set(macos) != {"binary_signature", "notarization", "gatekeeper"}:
        raise Failed("the macOS signing state does not contain the three required checks")
    rebased: Dict[str, Dict[str, Any]] = {}
    for name, check in macos.items():
        if not isinstance(check, dict) or "state" not in check:
            raise Failed(f"the macOS {name} state is malformed")
        item = dict(check)
        if item["state"] not in {"verified", "failed", "blocked", "untested"}:
            raise Failed(f"the macOS {name} state is not recognized")
        if item["state"] == "verified":
            for field in ("reason", "verified_utc", "identity", "proof"):
                if field not in item:
                    raise Failed(f"the macOS {name} verified state is missing {field}")
            if not UTC_PATTERN.fullmatch(str(item["verified_utc"])):
                raise Failed(f"the macOS {name} verified_utc is malformed")
        elif item["state"] == "failed":
            for field in ("reason", "proof"):
                if field not in item:
                    raise Failed(f"the macOS {name} failed state is missing {field}")
        proof = item.get("proof")
        if isinstance(proof, dict) and "path" in proof:
            resolved = (path.parent / str(proof["path"])).resolve()
            if not resolved.is_file():
                raise Failed(f"the macOS {name} proof file is missing")
            item["proof"] = file_ref(resolved, base)
        elif item["state"] in {"verified", "failed"}:
            raise Failed(f"the macOS {name} state needs a proof file")
        rebased[name] = item
    return rebased


def macos_for_record(
    args: argparse.Namespace,
    target: str,
    base: Path,
) -> Any:
    if target not in APPLE_TARGETS:
        return "not_applicable"
    state = getattr(args, "macos_state", None)
    if state:
        path = resolve_file(state, "macOS signing state")
        return read_macos_state(path, base)
    return macos_preflight(args)


def codesign_identity(executable: Path) -> str:
    result = run_tool(["codesign", "-dv", "--verbose=4", str(executable)], timeout=60)
    display = (result.stdout or "") + (result.stderr or "")
    authority = ""
    team = ""
    for line in display.splitlines():
        if line.startswith("Authority=") and "Developer ID Application:" in line:
            authority = line.split("=", 1)[1].strip()
        elif line.startswith("TeamIdentifier="):
            team = line.split("=", 1)[1].strip()
    return f"{authority} ({team})" if authority and team else (authority or "Developer ID Application")


def gatekeeper_check(artifact: Path, base: Path) -> Tuple[Dict[str, Any], bool]:
    suffix = artifact.suffix.lower()
    spctl = platform_tool_command("spctl")
    if suffix in {".dmg", ".pkg"}:
        command = [
            spctl, "--assess", "--type", "open",
            "--context", "context:primary-signature", "--verbose=4", str(artifact),
        ]
    else:
        command = [spctl, "--assess", "--type", "execute", "--verbose=4", str(artifact)]
    result = run_tool(command, timeout=120)
    transcript = scrub(
        "spctl:\n" + (result.stdout or "") + (result.stderr or ""),
        [str(artifact)],
    )
    proof = write_proof(base, f"{artifact.name}.gatekeeper", transcript)
    if result.returncode == 0:
        return check_verified(
            "Gatekeeper accepted the distributed artifact on the attested host",
            "gatekeeper:fresh-machine",
            proof,
        ), False
    return check_failed("Gatekeeper rejected the distributed artifact", proof), True


def run_macos(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    base = Path(args.record).expanduser().resolve().parent if args.record else Path.cwd()
    base.mkdir(parents=True, exist_ok=True)
    preflight = macos_preflight(args)
    checks: Dict[str, Dict[str, Any]] = {
        "binary_signature": preflight["binary_signature"],
        "notarization": preflight["notarization"],
        "gatekeeper": preflight["gatekeeper"],
    }
    failed = False
    identity = macos_identity(args)

    # 1. Sign and verify the executable.
    if checks["binary_signature"]["state"] != "blocked":
        executable = resolve_file(args.executable, "executable")
        command = [
            "codesign",
            "--force",
            "--options",
            "runtime",
            "--timestamp",
            "--sign",
            str(identity),
        ]
        keychain = getattr(args, "keychain", None) or os.environ.get(MACOS_KEYCHAIN_ENV)
        if keychain:
            command.extend(["--keychain", keychain])
        command.append(str(executable))
        result = run_tool(command, timeout=600)
        verify = run_tool(["codesign", "--verify", "--strict", "--verbose=2", str(executable)], timeout=120)
        transcript = scrub(
            "codesign sign:\n" + (result.stdout or "") + (result.stderr or "")
            + "\ncodesign verify:\n" + (verify.stdout or "") + (verify.stderr or ""),
            [identity, str(executable)],
        )
        proof = write_proof(base, f"{executable.name}.codesign", transcript)
        if result.returncode == 0 and verify.returncode == 0:
            checks["binary_signature"] = check_verified(
                "Developer ID Application signature verified", codesign_identity(executable), proof
            )
        else:
            checks["binary_signature"] = check_failed("codesign signing or verification failed", proof)
            failed = True

    # 2. Submit a notary-supported container and retain the request id.
    if checks["notarization"]["state"] != "blocked" and checks["binary_signature"]["state"] == "failed":
        checks["notarization"] = check_blocked(
            "binary signing failed; the executable was not submitted to the Apple notary"
        )
    if checks["notarization"]["state"] != "blocked":
        container_value = getattr(args, "container", None)
        if container_value:
            container = resolve_file(container_value, "notary container")
        else:
            executable = resolve_file(args.executable, "executable")
            container = executable.with_name(executable.name + "-notary.zip")
            ditto = run_tool(["ditto", "-c", "-k", "--keepParent", str(executable), str(container)], timeout=600)
            if ditto.returncode != 0:
                proof = write_proof(base, f"{executable.name}.notary", "ditto could not create the notary container")
                checks["notarization"] = check_failed("the notary upload container could not be created", proof)
                failed = True
        if checks["notarization"]["state"] != "failed":
            command = ["xcrun", "notarytool", "submit", str(container), "--wait", "--output-format", "json"]
            profile = notary_profile(args)
            api_key = notary_api_key(args)
            if profile:
                command.extend(["--keychain-profile", profile])
            elif api_key:
                key, key_id, issuer = api_key
                command.extend([
                    "--key", str(key), "--key-id", key_id, "--issuer", issuer,
                ])
            try:
                result = run_tool(command, timeout=getattr(args, "timeout", 3600))
            except Blocked as error:
                checks["notarization"] = check_blocked(error.reason)
            else:
                transcript = scrub(
                    "notarytool:\n" + (result.stdout or "") + (result.stderr or ""),
                    [str(api_key[0]) if api_key else "", identity or "", str(container)],
                )
                proof = write_proof(base, f"{container.name}.notary", transcript)
                try:
                    response = json.loads(result.stdout)
                except json.JSONDecodeError:
                    response = {}
                request_id = str(response.get("id") or "")
                status = str(response.get("status") or "").lower()
                if result.returncode == 0 and status == "accepted":
                    reason = f"Apple notary accepted request {request_id}".strip()
                    if getattr(args, "staple", False):
                        if container.suffix.lower() not in {".dmg", ".pkg"}:
                            checks["notarization"] = check_failed(
                                "stapling was requested but the upload container is not staplable",
                                proof,
                            )
                            failed = True
                        else:
                            staple = run_tool(
                                ["xcrun", "stapler", "staple", str(container)], timeout=300
                            )
                            validate = run_tool(
                                ["xcrun", "stapler", "validate", str(container)], timeout=120
                            )
                            transcript = scrub(
                                transcript
                                + "\nstapler staple:\n" + (staple.stdout or "") + (staple.stderr or "")
                                + "\nstapler validate:\n" + (validate.stdout or "") + (validate.stderr or ""),
                                [identity or "", str(container)],
                            )
                            proof = write_proof(base, f"{container.name}.notary", transcript)
                            if staple.returncode == 0 and validate.returncode == 0:
                                checks["notarization"] = check_verified(
                                    reason + " and ticket stapled", f"notary:{request_id}" if request_id else "notary:accepted", proof
                                )
                            else:
                                checks["notarization"] = check_failed(
                                    "Apple accepted the submission but the staple ticket did not validate",
                                    proof,
                                )
                                failed = True
                    else:
                        checks["notarization"] = check_verified(
                            reason,
                            f"notary:{request_id}" if request_id else "notary:accepted",
                            proof,
                        )
                elif status in {"invalid", "rejected"}:
                    checks["notarization"] = check_failed(
                        f"Apple notary returned {status or 'a rejection'}", proof
                    )
                    failed = True
                else:
                    checks["notarization"] = check_blocked(
                        "the Apple notary service could not be reached or did not return a decision"
                    )

    # 3. Assess the actual distributed artifact on a freshly attested host.
    if checks["gatekeeper"]["state"] != "blocked":
        artifact = gatekeeper_artifact(args)
        assert artifact is not None
        checks["gatekeeper"], gatekeeper_failed = gatekeeper_check(artifact, base)
        if gatekeeper_failed:
            failed = True

    fragment = {
        "schema_version": SCHEMA_VERSION,
        "kind": "macos_signing_state",
        "macos": checks,
    }
    code = EXIT_FAILED if failed else EXIT_OK
    if not failed and any(check["state"] == "blocked" for check in checks.values()):
        code = EXIT_BLOCKED
    return fragment, code


# ---------------------------------------------------------------------------
# Commands


def command_sign(args: argparse.Namespace) -> int:
    archive = resolve_file(args.archive, "archive")
    base = record_base(args.record, archive)
    record = base_record(args.target, archive, base)
    try:
        record["macos"] = macos_for_record(args, args.target, base)
    except CheckError as error:
        return finish(record, error, args)

    try:
        verify_checksum(archive, args.checksum, args.no_checksum)
        if not args.key:
            raise Blocked("no authorized archive signing key is configured")
        if not args.public_key:
            raise Blocked("no archive signing public key is configured")
        if not args.fingerprint:
            raise Blocked("no pinned trust-root fingerprint is configured")
        if not args.backend:
            raise Blocked("no signing backend is configured")
        fingerprint = normalize_fingerprint(args.fingerprint)
        private_key = resolve_file(args.key, "private key")
        public_key = resolve_file(args.public_key, "public key")
        if args.backend not in SIGNATURE_SUFFIX:
            raise Usage(f"unsupported signing backend: {args.backend}")
        signature = signature_path(archive, args.backend, args.signature)
        relative_to_base(signature, base)
        if signature.exists() and not args.force:
            raise Failed("a detached signature already exists; pass --force to replace it")
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-sign-") as scratch_value:
            scratch = Path(scratch_value)
            validate_public_key(args.backend, public_key, fingerprint, scratch)
            validate_private_key(args.backend, private_key, fingerprint, scratch)
            before = sha256_file(archive)
            temporary = signature.with_name(signature.name + ".tmp")
            if temporary.exists():
                temporary.unlink()
            try:
                backend_sign(args.backend, archive, private_key, temporary)
                if sha256_file(archive) != before:
                    raise Failed("the archive changed while it was being signed")
                verify_checksum(archive, args.checksum, args.no_checksum)
                ok, transcript = backend_verify(args.backend, archive, public_key, temporary, scratch)
                if not ok:
                    raise Failed("the new detached signature did not verify against the pinned public key")
                os.replace(temporary, signature)
            finally:
                if temporary.exists():
                    temporary.unlink()
        proof = file_ref(signature, base)
        key_id = ""
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-identity-") as scratch_value:
            _, key_id = trust_fingerprint(args.backend, public_key, Path(scratch_value))
        apply_archive_check(
            record,
            check_verified(
                "detached archive signature verified against the pinned trust root",
                identity_for(args.backend, fingerprint, key_id),
                proof,
            ),
        )
        return finish_record(record, args)
    except CheckError as error:
        return finish(record, error, args, redactions=[args.key, args.public_key])


def command_verify(args: argparse.Namespace) -> int:
    archive = resolve_file(args.archive, "archive")
    base = record_base(args.record, archive)
    record = base_record(args.target, archive, base)
    try:
        record["macos"] = macos_for_record(args, args.target, base)
    except CheckError as error:
        return finish(record, error, args)

    try:
        verify_checksum(archive, args.checksum, args.no_checksum)
        if not args.backend:
            raise Blocked("no verification backend is configured")
        if args.backend not in SIGNATURE_SUFFIX:
            raise Usage(f"unsupported signing backend: {args.backend}")
        if not args.trust_root:
            raise Blocked("no trust root is configured")
        if not args.fingerprint:
            raise Blocked("no pinned trust-root fingerprint is configured")
        fingerprint = normalize_fingerprint(args.fingerprint)
        trust_root = resolve_file(args.trust_root, "trust root")
        signature = signature_path(archive, args.backend, args.signature)
        if not signature.is_file():
            if args.require_signature:
                raise Failed("the expected detached signature is missing")
            raise Blocked("the archive has no detached signature; a SHA-256 file is not a signature")
        signature = signature.resolve()
        relative_to_base(signature, base)
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-verify-") as scratch_value:
            scratch = Path(scratch_value)
            actual, key_id = validate_public_key(args.backend, trust_root, fingerprint, scratch)
            before = sha256_file(archive)
            ok, transcript = backend_verify(args.backend, archive, trust_root, signature, scratch)
            if sha256_file(archive) != before:
                raise Failed("the archive changed while it was being verified")
            if not ok:
                proof = write_proof(
                    base,
                    f"{archive.name}.{args.backend}.verify-failure",
                    transcript or "detached signature verification failed",
                    redactions=[args.trust_root, str(trust_root)],
                )
                apply_archive_check(
                    record,
                    check_failed(
                        "the detached signature does not match the archive and pinned trust root",
                        proof,
                    ),
                )
                return finish_record(record, args, EXIT_FAILED)
        apply_archive_check(
            record,
            check_verified(
                "detached archive signature independently verified against the pinned trust root",
                identity_for(args.backend, actual, key_id),
                file_ref(signature, base),
            ),
        )
        return finish_record(record, args)
    except CheckError as error:
        return finish(record, error, args, redactions=[args.trust_root])


def command_preflight(args: argparse.Namespace) -> int:
    archive = resolve_file(args.archive, "archive")
    base = record_base(args.record, archive)
    record = base_record(args.target, archive, base)
    try:
        record["macos"] = macos_for_record(args, args.target, base)
    except CheckError as error:
        return finish(record, error, args)
    try:
        verify_checksum(archive, args.checksum, args.no_checksum)
        if not args.backend or not args.key or not args.public_key or not args.fingerprint:
            raise Blocked("archive signing backend, key, public key and fingerprint are not all configured")
        if args.backend not in SIGNATURE_SUFFIX:
            raise Usage(f"unsupported signing backend: {args.backend}")
        fingerprint = normalize_fingerprint(args.fingerprint)
        private_key = resolve_file(args.key, "private key")
        public_key = resolve_file(args.public_key, "public key")
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-preflight-") as scratch_value:
            scratch = Path(scratch_value)
            actual, key_id = validate_public_key(args.backend, public_key, fingerprint, scratch)
            validate_private_key(args.backend, private_key, fingerprint, scratch)
        apply_archive_check(
            record,
            check_untested(
                "archive signing configuration is ready; run sign on the final archive bytes"
            ),
        )
        record["archive_signature"]["identity"] = identity_for(args.backend, actual, key_id)
        return finish_record(record, args)
    except CheckError as error:
        return finish(record, error, args, redactions=[args.key, args.public_key])


def command_macos_gatekeeper(args: argparse.Namespace) -> int:
    base = Path(args.record).expanduser().resolve().parent if args.record else Path.cwd()
    base.mkdir(parents=True, exist_ok=True)
    if args.macos_state:
        try:
            checks = read_macos_state(resolve_file(args.macos_state, "macOS signing state"), base)
        except CheckError as error:
            fragment = {
                "schema_version": SCHEMA_VERSION,
                "kind": "macos_signing_state",
                "macos": {
                    "binary_signature": check_blocked(error.reason),
                    "notarization": check_blocked(error.reason),
                    "gatekeeper": check_blocked(error.reason),
                },
            }
            return emit_macos_fragment(fragment, args, EXIT_BLOCKED)
    else:
        checks = {
            "binary_signature": check_blocked("not evaluated by the gatekeeper-only workflow"),
            "notarization": check_blocked("not evaluated by the gatekeeper-only workflow"),
            "gatekeeper": check_blocked("Gatekeeper assessment was not run"),
        }

    artifact = Path(args.artifact).expanduser()
    failed = False
    if platform.system() != "Darwin":
        checks["gatekeeper"] = check_blocked("a native macOS runner is required")
    elif not artifact.is_file():
        checks["gatekeeper"] = check_blocked("the distributed artifact is not available")
    elif not args.fresh_machine:
        checks["gatekeeper"] = check_blocked("Gatekeeper assessment requires explicit fresh-machine attestation")
    elif not shutil.which("spctl"):
        checks["gatekeeper"] = check_blocked("spctl is unavailable on this macOS runner")
    else:
        checks["gatekeeper"], failed = gatekeeper_check(artifact.resolve(), base)

    fragment = {
        "schema_version": SCHEMA_VERSION,
        "kind": "macos_signing_state",
        "macos": checks,
    }
    code = EXIT_FAILED if failed else (
        EXIT_OK if checks["gatekeeper"]["state"] == "verified" else EXIT_BLOCKED
    )
    return emit_macos_fragment(fragment, args, code)


def emit_macos_fragment(fragment: Dict[str, Any], args: argparse.Namespace, code: int) -> int:
    text = json.dumps(fragment, indent=2, sort_keys=True) + "\n"
    if args.record and args.record != "-":
        path = Path(args.record).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    if code == EXIT_BLOCKED and args.allow_blocked:
        return EXIT_OK
    return code


def command_macos(args: argparse.Namespace) -> int:
    try:
        fragment, code = run_macos(args)
    except CheckError as error:
        fragment = {
            "schema_version": SCHEMA_VERSION,
            "kind": "macos_signing_state",
            "macos": {
                "binary_signature": check_blocked(error.reason),
                "notarization": check_blocked(error.reason),
                "gatekeeper": check_blocked(error.reason),
            },
        }
        code = EXIT_BLOCKED
    return emit_macos_fragment(fragment, args, code)


def finish(record: Dict[str, Any], error: CheckError, args: argparse.Namespace, redactions: Iterable[object] = ()) -> int:
    state = error.state
    if state == "failed":
        base = record_base(args.record, Path(args.archive).expanduser().resolve())
        proof = write_proof(
            base,
            f"{Path(args.archive).name}.signature-failure",
            scrub(error.reason, redactions),
            redactions=redactions,
        )
        apply_archive_check(record, check_failed(error.reason, proof))
    else:
        apply_archive_check(record, check_blocked(error.reason))
    code = EXIT_FAILED if state == "failed" else EXIT_BLOCKED
    return finish_record(record, args, code)


def finish_record(record: Dict[str, Any], args: argparse.Namespace, code: int = EXIT_OK) -> int:
    text = json.dumps(record, indent=2, sort_keys=True) + "\n"
    if args.record and args.record != "-":
        path = Path(args.record).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    if code == EXIT_BLOCKED and getattr(args, "allow_blocked", False):
        return EXIT_OK
    return code


def add_record_arguments(parser: argparse.ArgumentParser, *, backend_required: bool) -> None:
    parser.add_argument("--archive", required=True, help="final archive bytes")
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--record", help="write the signing record here instead of stdout ('-' means stdout)")
    parser.add_argument("--checksum", help="existing SHA-256 file (default: <archive>.sha256)")
    parser.add_argument("--no-checksum", action="store_true", help="skip the final SHA-256 compatibility check")
    parser.add_argument("--backend", required=backend_required, choices=("openssl", "minisign"))
    parser.add_argument("--signature", help="detached signature path (default: archive + backend suffix)")
    parser.add_argument("--allow-blocked", action="store_true", help="exit zero for an explicit blocked state")


def add_macos_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--identity", help=f"Developer ID Application identity (env {MACOS_IDENTITY_ENV})")
    parser.add_argument("--keychain", help=f"codesign keychain (env {MACOS_KEYCHAIN_ENV})")
    parser.add_argument("--notary-profile", help=f"notarytool keychain profile (env {NOTARY_PROFILE_ENV})")
    parser.add_argument("--notary-key", help=f"notary API private key path (env {NOTARY_KEY_ENV})")
    parser.add_argument("--notary-key-id", help=f"notary API key id (env {NOTARY_KEY_ID_ENV})")
    parser.add_argument("--notary-issuer", help=f"notary API issuer id (env {NOTARY_ISSUER_ENV})")
    parser.add_argument("--gatekeeper-artifact", help=f"distributed artifact to assess (env {GATEKEEPER_ARTIFACT_ENV})")
    parser.add_argument("--fresh-machine", action="store_true", help="operator attests this is a fresh test machine")
    parser.add_argument("--macos-state", help="merge a macos workflow fragment produced before final packaging")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sign-package.sh",
        description="Sign or verify final archive bytes and record macOS qualification.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sign = subparsers.add_parser("sign", help="produce a detached signature over final archive bytes")
    add_record_arguments(sign, backend_required=False)
    sign.add_argument("--key", help="authorized private signing key")
    sign.add_argument("--public-key", help="public key matching the private key")
    sign.add_argument("--fingerprint", help="pinned SHA-256 trust-root fingerprint")
    sign.add_argument("--force", action="store_true", help="replace an existing detached signature")
    add_macos_arguments(sign)
    sign.set_defaults(handler=command_sign)

    verify = subparsers.add_parser("verify", help="independently verify a detached signature")
    add_record_arguments(verify, backend_required=False)
    verify.add_argument("--trust-root", help="pinned public key or certificate")
    verify.add_argument("--fingerprint", help="pinned SHA-256 trust-root fingerprint")
    verify.add_argument("--require-signature", action="store_true", help="fail rather than block when the signature is missing")
    add_macos_arguments(verify)
    verify.set_defaults(handler=command_verify)

    preflight = subparsers.add_parser("preflight", help="report archive and macOS signing readiness")
    add_record_arguments(preflight, backend_required=False)
    preflight.add_argument("--key", help="authorized private signing key")
    preflight.add_argument("--public-key", help="public key matching the private key")
    preflight.add_argument("--fingerprint", help="pinned SHA-256 trust-root fingerprint")
    add_macos_arguments(preflight)
    preflight.set_defaults(handler=command_preflight)

    macos = subparsers.add_parser("macos", help="sign, notarize and assess a macOS artifact")
    macos.add_argument("--executable", required=True, help="executable to Developer ID sign")
    macos.add_argument("--container", help="notary-supported zip/dmg/pkg upload container")
    macos.add_argument("--staple", action="store_true", help="staple and validate the notary ticket on a dmg/pkg")
    macos.add_argument("--record", help="write the macOS workflow fragment here")
    macos.add_argument("--allow-blocked", action="store_true", help="exit zero for an explicit blocked state")
    macos.add_argument("--timeout", type=int, default=3600, help="notary submission timeout in seconds")
    add_macos_arguments(macos)
    macos.set_defaults(handler=command_macos, archive=None, target=APPLE_TARGET)

    gatekeeper = subparsers.add_parser(
        "macos-gatekeeper",
        help="assess the final distributed artifact on a fresh macOS host",
    )
    gatekeeper.add_argument("--artifact", required=True, help="final distributed artifact")
    gatekeeper.add_argument("--record", help="write the macOS workflow fragment here")
    gatekeeper.add_argument("--allow-blocked", action="store_true", help="exit zero for an explicit blocked state")
    gatekeeper.add_argument("--macos-state", help="previous macOS fragment to update")
    gatekeeper.add_argument("--fresh-machine", action="store_true", help="operator attests this is a fresh test machine")
    gatekeeper.set_defaults(handler=command_macos_gatekeeper, archive=None, target=APPLE_TARGET)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except Usage as error:
        sys.stderr.write(f"sign-package: {trim_reason(error.reason)}\n")
        return EXIT_USAGE
    except CheckError as error:
        code = EXIT_FAILED if error.state == "failed" else EXIT_BLOCKED
        sys.stderr.write(f"sign-package: {trim_reason(error.reason)}\n")
        return code
    except OSError as error:
        sys.stderr.write(f"sign-package: operation failed: {error.strerror or error}\n")
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
