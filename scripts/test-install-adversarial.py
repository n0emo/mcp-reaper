#!/usr/bin/env python3
"""Black-box conformance tests for the optional startup installer.

These tests never import the installer. They drive the public command-line
interface in a throwaway resource directory and compare exact bytes.

Expected interface (checked from ``--help`` before any test runs)::

    python3 scripts/install-bridge.py install   --resource-dir DIR --payload PAYLOAD_DIR [--manifest PACKAGE.json] [--startup|--no-startup]
    python3 scripts/install-bridge.py install   ...              # repeat to upgrade
    python3 scripts/install-bridge.py uninstall --resource-dir DIR
    python3 scripts/install-bridge.py status    --resource-dir DIR
    python3 scripts/install-bridge.py recover   --resource-dir DIR

``--payload`` must contain flat Lua modules beside ``mcp_reaper_bridge.lua``;
the optional package manifest is the schema-shaped ``package.json``. The suite
also accepts a ``--package``-style helper and a separate ``upgrade``
subcommand when advertised. A resource root may be reached through a symlink;
the installer must canonicalize it. Exit code zero means the requested
operation completed. A refused operation must exit non-zero, leave user bytes
intact, and report a conflict rather than an unhandled crash.

Interruption uses a subprocess-only filesystem hook to stop the real CLI
immediately at a selected atomic replace or unlink. It needs no production
failpoint or filesystem-specific immutable flag.

The suite uses only temporary directories. It never reads or writes a real
REAPER profile.
"""

import argparse
import dataclasses
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import traceback


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "install-adversarial"
DEFAULT_HELPER = ROOT / "scripts" / "install-bridge.py"
STARTUP_REL = Path("Scripts") / "__startup.lua"


class SkipTest(Exception):
    pass


class InterfaceError(RuntimeError):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def normalize_rel(value):
    text = str(value).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return Path(text).as_posix()


def write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def tree_snapshot(root, *, include_dirs=False):
    """Return files, symlinks and modes below root, keyed by relative path."""
    root = Path(root)
    result = {}
    if not root.exists() and not root.is_symlink():
        return result
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[rel] = ("symlink", os.readlink(path))
        elif path.is_file():
            result[rel] = ("file", path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        elif include_dirs and path.is_dir():
            result[rel] = ("directory", stat.S_IMODE(path.stat().st_mode))
    return result


def assert_tree_equal(before, after, label):
    if before != after:
        changed = sorted(set(before) | set(after))
        details = [key for key in changed if before.get(key) != after.get(key)]
        raise AssertionError(f"{label}: filesystem changed unexpectedly: {details[:12]}")


def without_receipts(snapshot):
    """Ignore receipts and private lock/staging state; the schema permits both."""
    def internal(path):
        return any(
            part == ".mcp-reaper" or part.startswith(".mcp-reaper")
            for part in path.replace("\\", "/").split("/")
        )
    return {
        path: value for path, value in snapshot.items()
        if not (path.endswith(".json") or "receipt" in path.lower() or internal(path))
    }


@dataclasses.dataclass
class Result:
    command: list
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def text(self):
        return (self.stdout + b"\n" + self.stderr).decode("utf-8", "replace")

    @property
    def payload(self):
        return extract_json(self.stdout) or extract_json(self.stderr)

    def describe(self):
        return (
            f"command: {subprocess.list2cmdline([str(part) for part in self.command])}\n"
            f"exit: {self.returncode}\n"
            f"stdout:\n{self.stdout.decode('utf-8', 'replace')}\n"
            f"stderr:\n{self.stderr.decode('utf-8', 'replace')}"
        )


def extract_json(data):
    text = data.decode("utf-8", "replace").strip() if isinstance(data, bytes) else str(data).strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    candidates = [text]
    candidates.extend(reversed(text.splitlines()))
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
        except (ValueError, TypeError):
            value = None
        if isinstance(value, dict):
            return value
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                value, end = decoder.raw_decode(candidate[index:])
            except ValueError:
                continue
            if isinstance(value, dict) and not candidate[index + end:].strip():
                return value
    return None


def expect_ok(result, label):
    if result.returncode != 0:
        raise AssertionError(f"{label}: expected success\n{result.describe()}")
    return result


def expect_conflict(result, label):
    if result.returncode == 0:
        raise AssertionError(f"{label}: expected a refusal, got success\n{result.describe()}")
    if "Traceback (most recent call last)" in result.stderr.decode("utf-8", "replace"):
        raise AssertionError(f"{label}: refusal raised an unhandled exception\n{result.describe()}")
    payload = result.payload
    if payload is not None:
        status = str(payload.get("status", payload.get("result", ""))).lower()
        if payload.get("ok") is True:
            raise AssertionError(f"{label}: refusal reported ok=true\n{result.describe()}")
        if status and status in {"ok", "installed", "success", "uninstalled"}:
            raise AssertionError(f"{label}: refusal reported success status {status!r}\n{result.describe()}")
    return result


class Installer:
    """Thin wrapper over the helper's public CLI, validated from --help."""

    SUBCOMMANDS = ("install", "upgrade", "uninstall", "status", "recover")
    RESOURCE_OPTIONS = ("--resource-dir", "--resource-root", "--resources")
    PACKAGE_OPTIONS = ("--package", "--package-json", "--manifest")
    PAYLOAD_OPTIONS = ("--payload", "--payload-dir")

    def __init__(self, helper, verbose=False):
        self.helper = Path(helper)
        self.verbose = verbose
        self.help_result = self._help([])
        top_help = self._help_text(self.help_result)
        self.help_text = top_help
        # A subcommand dispatcher commonly exposes options only in each
        # subcommand's own help. Discover both forms without polling.
        top_usage = re.search(r"usage:[^\n]*\{([^}]+)\}", top_help, flags=re.IGNORECASE)
        if top_usage:
            advertised = {item.strip() for item in top_usage.group(1).split(",") if item.strip()}
            subcommand_names = advertised & set(self.SUBCOMMANDS)
        else:
            subcommand_names = {
                name for name in self.SUBCOMMANDS
                if re.search(rf"(?<![\w-]){name}(?![\w-])", top_help)
            }
        for name in sorted(subcommand_names):
            sub_help = self._help([name])
            self.help_text += "\n" + self._help_text(sub_help)
        self.options = set(re.findall(r"--[A-Za-z0-9][A-Za-z0-9-]*", self.help_text))
        usage_choices = re.search(r"usage:[^\n]*\{([^}]+)\}", top_help, flags=re.IGNORECASE)
        if usage_choices:
            advertised = {item.strip() for item in usage_choices.group(1).split(",") if item.strip()}
            self.subcommands = advertised & set(self.SUBCOMMANDS)
        else:
            self.subcommands = {
                name for name in self.SUBCOMMANDS if re.search(rf"(?<![\w-]){name}(?![\w-])", self.help_text)
            }
        self.resource_option = self._first_option(self.RESOURCE_OPTIONS)
        self.package_option = self._first_option(self.PACKAGE_OPTIONS)
        self.payload_option = self._first_option(self.PAYLOAD_OPTIONS)
        self.manifest_option = "--manifest" if "--manifest" in self.options else None
        self.adopt_option = "--adopt-existing" in self.options
        self.replace_unrelated_option = "--replace-unrelated" in self.options
        self.json_option = "--json" in self.options
        self.startup_option = "--startup" in self.options
        self.no_startup_option = "--no-startup" in self.options
        self.startup_mode_option = self._first_option(("--startup-mode", "--startup-state"))
        self.startup_takes_value = bool(re.search(
            r"--startup\s+(\{[^}]*on[^}]*\}|on\|off|MODE|STATE|BOOLEAN|auto|on\b)",
            self.help_text,
            flags=re.IGNORECASE,
        ))
    def _help(self, arguments):
        return subprocess.run(
            [sys.executable, str(self.helper), *arguments, "--help"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )

    @staticmethod
    def _help_text(result):
        return (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")

    def _first_option(self, choices):
        for choice in choices:
            if choice in self.options:
                return choice
        return None

    def validate(self):
        missing = []
        for command in ("install", "uninstall", "status"):
            if command not in self.subcommands:
                missing.append(f"{command} subcommand")
        if self.resource_option is None:
            missing.append("--resource-dir (or --resource-root/--resources)")
        if self.package_option is None and self.payload_option is None:
            missing.append("--payload DIR (or --package PACKAGE.json)")
        if not (
            (self.startup_option and self.no_startup_option)
            or self.startup_mode_option is not None
            or (self.startup_option and self.startup_takes_value)
        ):
            missing.append("--startup and --no-startup (or --startup-mode on|off)")
        if self.help_result.returncode not in (0, 1):
            missing.append(f"--help exited {self.help_result.returncode}")
        if missing:
            raise InterfaceError(
                "install-bridge.py --help does not advertise: "
                + ", ".join(missing)
                + "\n\nCurrent help:\n"
                + self.help_text.strip()
            )

    def operation_name(self, operation):
        if operation == "upgrade" and "upgrade" not in self.subcommands:
            # An install that detects an existing receipt may be the upgrade
            # path. Keep the suite usable, but report the narrower interface.
            return "install"
        return operation

    @staticmethod
    def _package_parts(package):
        if package is None:
            return None, None
        if isinstance(package, Package):
            return package.path, package.payload_dir
        path = Path(package)
        payload = path.parent / "payload"
        return path, payload

    def command(self, operation, resource_dir, package=None, startup=None, extra=(), json_output=True):
        args = [
            sys.executable,
            str(self.helper),
            self.operation_name(operation),
            self.resource_option,
            str(resource_dir),
        ]
        package_path, payload_dir = self._package_parts(package)
        if payload_dir is not None and self.payload_option:
            args += [self.payload_option, str(payload_dir)]
            if self.manifest_option and package_path is not None and package_path.is_file():
                args += [self.manifest_option, str(package_path)]
        elif package_path is not None:
            if self.package_option is None:
                raise InterfaceError("The helper has no payload or package option")
            args += [self.package_option, str(package_path)]
        if startup is True:
            if self.startup_option and self.startup_takes_value:
                args += ["--startup", "on"]
            elif self.startup_option:
                args.append("--startup")
            elif self.startup_mode_option:
                args += [self.startup_mode_option, "on"]
            else:
                raise InterfaceError("The helper has no way to enable startup")
        elif startup is False:
            if self.no_startup_option:
                args.append("--no-startup")
            elif self.startup_option and self.startup_takes_value:
                args += ["--startup", "off"]
            elif self.startup_mode_option:
                args += [self.startup_mode_option, "off"]
            else:
                raise InterfaceError("The helper has no way to disable startup")
        if json_output and self.json_option:
            args.append("--json")
        args.extend(str(item) for item in extra)
        return args

    def run(self, operation, resource_dir, package=None, startup=None, extra=(),
            env=None, timeout=90, json_output=True):
        command = self.command(
            operation, resource_dir, package=package, startup=startup,
            extra=extra, json_output=json_output,
        )
        environment = os.environ.copy()
        if env:
            environment.update(env)
        completed = subprocess.run(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        result = Result(command, completed.returncode, completed.stdout, completed.stderr)
        if self.verbose:
            print(result.describe())
        return result

    def start(self, operation, resource_dir, package=None, startup=None, extra=(),
              env=None, json_output=True):
        command = self.command(
            operation, resource_dir, package=package, startup=startup,
            extra=extra, json_output=json_output,
        )
        environment = os.environ.copy()
        if env:
            environment.update(env)
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return process, command

    def help_has(self, token):
        return token in self.options


class Package:
    def __init__(self, path, data, payload, entry, version, payload_dir):
        self.path = Path(path)
        self.data = data
        self.payload = payload          # normalized destination -> (bytes, kind)
        self.entry = entry
        self.version = version
        self.payload_dir = Path(payload_dir)


PACKAGE_FILES = {
    "entry": "bridge-entry.lua",
    "module_a": "module-a.lua",
    "module_a_v2": "module-a-v2.lua",
    "module_b": "module-b-v1.lua",
    "module_c": "module-c-v2.lua",
}


def fixture_bytes(name):
    path = FIXTURES / name
    if not path.is_file():
        raise AssertionError(f"Missing test fixture: {path}")
    return path.read_bytes()


def host_target():
    machine = platform.machine().lower()
    if sys.platform == "darwin":
        return "aarch64-apple-darwin" if machine in ("arm64", "aarch64") else "x86_64-apple-darwin"
    if os.name == "nt":
        return "aarch64-pc-windows-msvc" if machine in ("arm64", "aarch64") else "x86_64-pc-windows-msvc"
    return "aarch64-unknown-linux-gnu" if machine in ("arm64", "aarch64") else "x86_64-unknown-linux-gnu"


def make_server_archive():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        payload = b"fixture companion server\n"
        info = tarfile.TarInfo("mcp-reaper")
        info.size = len(payload)
        info.mode = 0o755
        archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def make_package(directory, version, module_names, extra_modules=0):
    """Create a package plus the flat payload directory the helper installs."""
    directory = Path(directory)
    package_dir = directory / f"package-{version.replace('.', '-')}"
    payload_dir = package_dir / "payload"
    package_dir.mkdir(parents=True, exist_ok=True)
    payload_dir.mkdir(parents=True, exist_ok=True)

    entry_source = fixture_bytes(f"package/{PACKAGE_FILES['entry']}").replace(
        b"{{VERSION}}", version.encode("ascii")
    )
    payload = {}
    bridge_files = []

    def add(filename, data, kind):
        write_bytes(payload_dir / filename, data)
        destination = f"Scripts/mcp-reaper/{filename}"
        payload[destination] = (data, kind)
        bridge_files.append({
            "source": {
                "path": filename,
                "bytes": len(data),
                "sha256": sha256(data),
            },
            "destination": destination,
            "role": kind,
        })
        return destination

    entry = add("mcp_reaper_bridge.lua", entry_source, "bridge_entry")
    for name in module_names:
        source = fixture_bytes(f"package/{PACKAGE_FILES[name]}")
        filename = {
            "module_a": "mcp_reaper_module_a.lua",
            "module_a_v2": "mcp_reaper_module_a.lua",
            "module_b": "mcp_reaper_module_b.lua",
            "module_c": "mcp_reaper_module_c.lua",
        }[name]
        data = source.replace(b"{{VERSION}}", version.encode("ascii"))
        add(filename, data, "bridge_module")
    for index in range(extra_modules):
        filename = f"mcp_reaper_extra_{index:03d}.lua"
        add(filename, f"return {{ id = {index}, version = {version!r} }}\n".encode("utf-8"),
            "bridge_module")

    manifest = f"mcp-reaper {version}\n".encode("utf-8")
    write_bytes(package_dir / "manifest.txt", manifest)
    server_archive = make_server_archive()
    write_bytes(package_dir / "server" / "mcp-reaper.tar.gz", server_archive)

    data = {
        "schema_version": 1,
        "name": "mcp-reaper",
        "version": version,
        "format": "ReaPack",
        "author": "Installer adversarial fixture",
        "manifest": {
            "path": "manifest.txt",
            "bytes": len(manifest),
            "sha256": sha256(manifest),
        },
        "bridge_files": bridge_files,
        "server_archive": {
            "path": "server/mcp-reaper.tar.gz",
            "bytes": len(server_archive),
            "sha256": sha256(server_archive),
        },
        "server_target": host_target(),
        "startup": "separate_opt_in",
        "source_commit": "0" * 40,
        "reapack_category": "mcp-reaper",
    }
    package_path = package_dir / "package.json"
    package_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return Package(package_path, data, payload, entry, version, payload_dir)


def package_v1(directory, extra_modules=0):
    return make_package(directory, "0.1.5", ("module_a", "module_b"), extra_modules)


def package_v2(directory, extra_modules=0):
    return make_package(directory, "0.1.6", ("module_a_v2", "module_c"), extra_modules)


def copy_payload(package, resource_dir):
    for destination, (data, _kind) in package.payload.items():
        write_bytes(Path(resource_dir) / destination, data)


def destination_path(resource_dir, destination):
    return Path(resource_dir) / normalize_rel(destination)


def find_receipts(resource_dir):
    root = Path(resource_dir)
    receipts = []
    if not root.is_dir():
        return receipts
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
            continue
        if path.suffix != ".json" and not any(
            token in path.name.lower() for token in ("receipt", "install")
        ):
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if (
            isinstance(value, dict)
            and value.get("schema_version") == 1
            and "install_id" in value
            and "owned_files" in value
            and "startup" in value
        ):
            receipts.append((path, value))
    return receipts


def read_receipt(resource_dir):
    receipts = find_receipts(resource_dir)
    if len(receipts) != 1:
        listing = []
        root = Path(resource_dir)
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    listing.append(path.relative_to(root).as_posix())
        raise AssertionError(
            f"Expected exactly one install receipt, found {len(receipts)}"
            f" under {resource_dir}; files: {listing[:40]}"
        )
    return receipts[0]


def assert_receipt(package, resource_dir, startup=None):
    path, receipt = read_receipt(resource_dir)
    assert receipt["schema_version"] == 1, receipt
    assert receipt["package_version"] == package.version, (path, receipt)
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*", receipt["install_id"]), receipt
    assert re.fullmatch(r"[a-f0-9]{64}", receipt["resource_identity"]), receipt
    assert re.fullmatch(r"[a-f0-9]{64}", receipt["manifest_sha256"]), receipt

    owned = {}
    for entry in receipt["owned_files"]:
        assert set(entry) == {"path", "sha256", "kind"}, entry
        assert re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]), entry
        destination = normalize_rel(entry["path"])
        assert destination not in owned, (path, destination)
        owned[destination] = (entry["sha256"], entry["kind"])
    expected = {
        normalize_rel(destination): (sha256(data), kind)
        for destination, (data, kind) in package.payload.items()
    }
    assert owned == expected, (path, owned, expected)

    state = receipt["startup"]["state"]
    assert receipt["startup"]["original_file"] in {"present", "absent"}, receipt
    if startup is None:
        assert state == "disabled", receipt
    elif startup is True:
        assert state in {"inserted", "existing_managed"}, receipt
        assert receipt["startup"].get("block_sha256"), receipt
        assert receipt["startup"].get("encoding") in {"utf8", "utf8_bom"}, receipt
        assert receipt["startup"].get("newline") in {"lf", "crlf"}, receipt
    return path, receipt


def assert_payload(resource_dir, package, present=True):
    for destination, (expected, _kind) in package.payload.items():
        path = destination_path(resource_dir, destination)
        if present:
            assert path.is_file(), f"Missing installed file {path}"
            actual = path.read_bytes()
            assert actual == expected, (
                f"Installed bytes differ for {destination}: "
                f"expected {sha256(expected)}, got {sha256(actual)}"
            )
        else:
            assert not path.exists(), f"Unowned installed file remains: {path}"


def assert_payload_absent(resource_dir, package):
    assert_payload(resource_dir, package, present=False)


def startup_path(resource_dir):
    return Path(resource_dir) / STARTUP_REL


def read_startup(resource_dir):
    path = startup_path(resource_dir)
    return path.read_bytes() if path.is_file() else None


def write_startup(resource_dir, data, mode=None):
    path = startup_path(resource_dir)
    write_bytes(path, data)
    if mode is not None:
        os.chmod(path, mode)


def insertion_segments(original, after):
    """Return inserted byte runs and reject any change to the original bytes."""
    if original == b"":
        return [after] if after else []
    index = after.find(original)
    if index >= 0:
        segments = []
        if index:
            segments.append(after[:index])
        tail = after[index + len(original):]
        if tail:
            segments.append(tail)
        return segments
    matcher = difflib.SequenceMatcher(None, original, after, autojunk=False)
    inserted = []
    changed = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            inserted.append(after[j1:j2])
        else:
            changed.append((tag, i1, i2, j1, j2, original[i1:i2], after[j1:j2]))
    if changed:
        raise AssertionError(
            "Installer changed bytes outside the managed block: "
            + repr(changed[:3])
        )
    return inserted


def assert_block_references_entry(block, package):
    text = block.decode("utf-8", "replace").replace("\\", "/")
    entry = package.entry
    basename = Path(entry).name
    assert entry in text or basename in text, (
        f"Managed block does not reference the installed entry point {entry!r}: "
        + text
    )


def assert_supported_startup(resource_dir, package, original, label,
                             newline=None, bom=False, before_existing=False):
    after = read_startup(resource_dir)
    assert after is not None, f"{label}: startup file was not written"
    if bom:
        assert after.startswith(b"\xef\xbb\xbf"), f"{label}: UTF-8 BOM was not preserved"
    segments = insertion_segments(original, after)
    block = b"".join(segments)
    assert block, f"{label}: no managed block was inserted"
    assert_block_references_entry(block, package)
    if newline == "crlf":
        assert b"\r\n" in block, f"{label}: expected CRLF in the managed block"
        assert not re.search(rb"(?<!\r)\n", block), f"{label}: bare LF in a CRLF block"
    elif newline == "lf":
        assert b"\r\n" not in block, f"{label}: unexpected CRLF in an LF block"
    if before_existing:
        offset = after.find(original)
        assert offset > 0, (
            f"{label}: the managed block must precede existing startup code "
            "so an early top-level return cannot skip it"
        )
    return after, block


def assert_startup_absent(resource_dir, label):
    data = read_startup(resource_dir)
    assert data is None, f"{label}: unexpected startup file remains: {data!r}"


def assert_startup_unchanged(resource_dir, original, label):
    data = read_startup(resource_dir)
    assert data == original, (
        f"{label}: startup bytes changed; expected {sha256(original)}, "
        f"got {sha256(data) if data is not None else 'absent'}"
    )


def assert_no_managed_startup(resource_dir, label):
    data = read_startup(resource_dir)
    if data is None:
        return
    text = data.decode("utf-8", "replace").upper()
    assert "MCP-REAPER" not in text and "MCP_REAPER" not in text, (
        f"{label}: a managed startup block remains"
    )


def lua_parses(path):
    luac = shutil.which("luac")
    if not luac:
        return None
    completed = subprocess.run(
        [luac, "-p", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return completed.returncode == 0, completed.stderr.decode("utf-8", "replace")


def assert_lua_parses(path, label):
    result = lua_parses(path)
    if result is None:
        return
    ok, error = result
    assert ok, f"{label}: generated startup is not valid Lua:\n{error}"


def assert_startup_loads_once(resource_dir, package, label):
    """Execute the generated startup twice in one Lua state and count loads."""
    lua = shutil.which("lua") or shutil.which("lua5.4") or shutil.which("lua5.3")
    if not lua:
        return
    startup = startup_path(resource_dir)
    harness = Path(resource_dir).parent / "startup-load-once.lua"
    harness.write_text(
        "local real_loadfile = loadfile\n"
        "local calls = {}\n"
        "local function loaded(path)\n"
        "  calls[#calls + 1] = tostring(path)\n"
        "  return function() return true end\n"
        "end\n"
        "loadfile = loaded\n"
        "dofile = function(path) return loaded(path)() end\n"
        "require = function(name) calls[#calls + 1] = 'require:' .. tostring(name); return true end\n"
        "reaper = { ShowConsoleMsg = function() end, GetResourcePath = function() return '' end }\n"
        "local chunk, problem = real_loadfile(" + json.dumps(str(startup)) + ")\n"
        "if not chunk then io.stderr:write(tostring(problem) .. '\\n'); os.exit(3) end\n"
        "chunk()\n"
        "local first = #calls\n"
        "chunk()\n"
        "local second = #calls\n"
        "io.write(first, ' ', second, '\\n')\n"
        "for _, value in ipairs(calls) do io.write(value, '\\n') end\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [lua, str(harness)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    assert completed.returncode == 0, (
        f"{label}: executing the generated startup failed:\n"
        f"{completed.stderr.decode('utf-8', 'replace')}"
    )
    lines = completed.stdout.decode("utf-8", "replace").splitlines()
    assert lines, f"{label}: Lua loader returned no output"
    first, second = (int(value) for value in lines[0].split())
    assert first == second == 1, (
        f"{label}: the entry point must load once per Lua instance; "
        f"first execution loaded {first}, second loaded {second}; records={lines[1:]}"
    )
    if len(lines) > 1:
        entry_name = Path(package.entry).name
        assert any(Path(record).name == entry_name for record in lines[1:]), (
            f"{label}: startup did not load {entry_name}; records={lines[1:]}"
        )


def tamper_marker(block):
    text = block.decode("utf-8", "replace")
    changed = text
    for token in ("BEGIN", "END", "MCP-REAPER", "MANAGED"):
        changed = re.sub(token, token[:-1] + "X", changed, flags=re.IGNORECASE)
    if changed == text:
        lines = text.splitlines(keepends=True)
        if lines:
            lines[0] = "-- marker tampered\n" + lines[0]
            changed = "".join(lines)
        else:
            changed = text + "\n"
    return changed.encode("utf-8")


def tamper_payload(block):
    text = block.decode("utf-8", "replace")
    lines = text.splitlines(keepends=True)
    for index in range(len(lines) - 1, -1, -1):
        upper = lines[index].upper()
        if "END" in upper or "FINISH" in upper:
            lines.insert(index, "-- tampered inside managed block\n")
            return "".join(lines).encode("utf-8")
    if len(lines) > 1:
        lines.insert(1, "-- tampered inside managed block\n")
        return "".join(lines).encode("utf-8")
    return (text + "-- tampered inside managed block\n").encode("utf-8")


def assert_conflict_receipt_or_absent(resource_dir):
    receipts = find_receipts(resource_dir)
    if receipts:
        for path, receipt in receipts:
            assert receipt["startup"]["state"] == "conflict", (
                f"{path}: a refused startup change committed startup state "
                f"{receipt['startup']['state']!r}"
            )


class Context:
    def __init__(self, installer, temp, verbose=False):
        self.installer = installer
        self.temp = Path(temp)
        self.verbose = verbose
        self._packages = {}

    def directory(self, name):
        path = self.temp / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def resource(self, name="resource"):
        return self.directory(name)

    def package(self, version="v1", modules=None, extra_modules=0):
        key = (version, tuple(modules) if modules else None, extra_modules)
        if key in self._packages:
            return self._packages[key]
        if version == "v1":
            if modules is None:
                package = package_v1(self.directory("packages"), extra_modules)
            else:
                package = make_package(self.directory("packages"), "0.1.5", modules, extra_modules)
        elif version == "v2":
            if modules is None:
                package = package_v2(self.directory("packages"), extra_modules)
            else:
                package = make_package(self.directory("packages"), "0.1.6", modules, extra_modules)
        elif version == "v1-large":
            package = package_v1(self.directory("packages"), extra_modules or 48)
        else:
            raise ValueError(version)
        self._packages[key] = package
        return package


CASES = []


def case(function):
    CASES.append(function)
    return function


@case
def default_leaves_startup_alone(ctx):
    """Default install does not create or edit startup, and uninstall reverses it."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = b"-- existing startup stays untouched\n"
    write_startup(resource, original, mode=0o640)
    before = tree_snapshot(resource)

    expect_ok(ctx.installer.run("install", resource, package.path), "default install")
    assert_startup_unchanged(resource, original, "default install")
    assert_payload(resource, package)
    _path, receipt = assert_receipt(package, resource, startup=None)
    assert receipt["startup"]["original_file"] == "present", receipt

    expect_ok(ctx.installer.run("uninstall", resource), "uninstall after default install")
    assert_startup_unchanged(resource, original, "uninstall after default install")
    assert_payload_absent(resource, package)
    assert not find_receipts(resource), "Uninstall left a receipt"
    if os.name == "posix":
        assert (startup_path(resource).stat().st_mode & 0o777) == 0o640, "Startup mode changed"
    assert_tree_equal(without_receipts(before), without_receipts(tree_snapshot(resource)), "default install/uninstall")


@case
def fresh_opt_in_is_idempotent(ctx):
    """Opt-in creates one managed block, repeats without duplication, and removes exactly."""
    resource = ctx.resource()
    package = ctx.package("v1")
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "fresh opt-in install",
    )
    first = read_startup(resource)
    assert first, "Opt-in install did not create startup"
    _path, receipt = assert_receipt(package, resource, startup=True)
    assert receipt["startup"]["original_file"] == "absent", receipt
    assert_block_references_entry(first, package)
    assert_startup_loads_once(resource, package, "fresh opt-in install")

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "repeated opt-in install",
    )
    assert read_startup(resource) == first, "Repeated install changed managed startup bytes"

    expect_ok(ctx.installer.run("uninstall", resource), "uninstall fresh opt-in")
    assert_startup_absent(resource, "uninstall fresh opt-in")
    assert_payload_absent(resource, package)
    assert not find_receipts(resource), "Uninstall left a receipt"


def adoption_arguments(installer):
    return ["--adopt-existing"] if installer.adopt_option else []


@case
def adoption_of_manual_install(ctx):
    """An identical manual installation is adopted without rewriting user bytes."""
    resource = ctx.resource()
    package = ctx.package("v1")
    copy_payload(package, resource)
    user_file = resource / "Scripts" / "user-notes.lua"
    write_bytes(user_file, b"return 'user file'\n")
    before = tree_snapshot(resource)

    expect_ok(
        ctx.installer.run(
            "install", resource, package.path, startup=False,
            extra=adoption_arguments(ctx.installer),
        ),
        "adopt manual installation",
    )
    assert_payload(resource, package)
    assert user_file.read_bytes() == b"return 'user file'\n"
    assert_startup_absent(resource, "adopt manual installation")
    assert_receipt(package, resource, startup=None)
    snapshot = tree_snapshot(resource)
    for relative, value in before.items():
        if relative.endswith("install-receipt.json") or "receipt" in relative.lower():
            continue
        assert snapshot.get(relative) == value, relative

    expect_ok(ctx.installer.run("uninstall", resource), "uninstall adopted installation")
    assert_payload_absent(resource, package)
    assert user_file.read_bytes() == b"return 'user file'\n", "Unattributed user file was removed"
    assert_startup_absent(resource, "uninstall adopted installation")


@case
def manual_install_requires_explicit_adoption(ctx):
    """Identical unowned files are a conflict unless adoption is requested."""
    if not ctx.installer.adopt_option:
        raise SkipTest("The helper has no --adopt-existing option to distinguish adoption")
    resource = ctx.resource()
    package = ctx.package("v1")
    copy_payload(package, resource)
    before = tree_snapshot(resource)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=False),
        "implicit adoption of unowned files",
    )
    assert_tree_equal(
        without_receipts(before), without_receipts(tree_snapshot(resource)),
        "implicit adoption refusal",
    )
    assert not find_receipts(resource), "A refused implicit adoption left a receipt"


@case
def existing_modified_destination_conflicts(ctx):
    """An existing destination with foreign bytes is never replaced silently."""
    resource = ctx.resource()
    package = ctx.package("v1")
    destination = destination_path(resource, package.entry)
    foreign = b"-- user-owned file at the managed entry path\n"
    write_bytes(destination, foreign)
    before = tree_snapshot(resource)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=False),
        "install over a foreign destination",
    )
    assert destination.read_bytes() == foreign, "Foreign destination was overwritten"
    assert_tree_equal(without_receipts(before), without_receipts(tree_snapshot(resource)), "foreign destination refusal")


@case
def startup_bom_and_crlf_round_trip(ctx):
    """BOM, CRLF, permissions and all unrelated bytes survive install/uninstall."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/bom-crlf.lua")
    write_startup(resource, original, mode=0o640)

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "BOM/CRLF opt-in install",
    )
    after, block = assert_supported_startup(
        resource, package, original, "BOM/CRLF", newline="crlf", bom=True,
    )
    assert after.startswith(b"\xef\xbb\xbf")
    _path, receipt = assert_receipt(package, resource, startup=True)
    assert receipt["startup"]["encoding"] == "utf8_bom", receipt
    assert receipt["startup"]["newline"] == "crlf", receipt
    assert_lua_parses(startup_path(resource), "BOM/CRLF")
    assert_startup_loads_once(resource, package, "BOM/CRLF install")

    expect_ok(ctx.installer.run("uninstall", resource), "BOM/CRLF uninstall")
    assert_startup_unchanged(resource, original, "BOM/CRLF uninstall")
    if os.name == "posix":
        assert (startup_path(resource).stat().st_mode & 0o777) == 0o640, "Startup mode changed"


@case
def startup_mixed_newlines_round_trip(ctx):
    """Mixed LF/CRLF outside the block is preserved byte for byte."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/mixed-newlines.lua")
    write_startup(resource, original)

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "mixed-newline opt-in install",
    )
    after, _block = assert_supported_startup(
        resource, package, original, "mixed newlines",
    )
    _path, receipt = assert_receipt(package, resource, startup=True)
    assert receipt["startup"]["newline"] in {"lf", "crlf"}, receipt

    expect_ok(ctx.installer.run("uninstall", resource), "mixed-newline uninstall")
    assert_startup_unchanged(resource, original, "mixed-newline uninstall")


@case
def startup_early_return_places_block_first(ctx):
    """A top-level return must not run before the managed loader."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/early-return.lua")
    write_startup(resource, original)

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "early-return opt-in install",
    )
    after, block = assert_supported_startup(
        resource, package, original, "early return", before_existing=True,
    )
    assert after.find(original) > 0, after
    assert block, block
    assert_lua_parses(startup_path(resource), "early return")
    assert_startup_loads_once(resource, package, "early-return install")

    expect_ok(ctx.installer.run("uninstall", resource), "early-return uninstall")
    assert_startup_unchanged(resource, original, "early-return uninstall")


@case
def startup_custom_code_without_trailing_newline(ctx):
    """Custom startup bytes without a final newline are retained exactly."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/custom-code.lua")
    assert not original.endswith(b"\n")
    write_startup(resource, original)

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "custom-code opt-in install",
    )
    assert_supported_startup(resource, package, original, "custom code")
    expect_ok(ctx.installer.run("uninstall", resource), "custom-code uninstall")
    assert_startup_unchanged(resource, original, "custom-code uninstall")


@case
def startup_empty_file_stays_present(ctx):
    """An originally present empty startup is restored, not deleted."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/empty.lua")
    assert original == b""
    write_startup(resource, original)

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "empty startup opt-in install",
    )
    assert_supported_startup(resource, package, original, "empty startup")
    _path, receipt = assert_receipt(package, resource, startup=True)
    assert receipt["startup"]["original_file"] == "present", receipt

    expect_ok(ctx.installer.run("uninstall", resource), "empty startup uninstall")
    assert startup_path(resource).is_file(), "An originally present empty startup was deleted"
    assert_startup_unchanged(resource, b"", "empty startup uninstall")


@case
def startup_unsupported_encoding_conflicts(ctx):
    """A non-UTF-8 startup is refused without rewriting a single byte."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/utf16le.lua")
    write_startup(resource, original)
    before = tree_snapshot(resource)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=True),
        "unsupported startup encoding",
    )
    assert_startup_unchanged(resource, original, "unsupported startup encoding")
    assert_payload_absent(resource, package)
    assert_conflict_receipt_or_absent(resource)
    assert_tree_equal(without_receipts(before), without_receipts(tree_snapshot(resource)), "unsupported encoding refusal")


@case
def unrelated_edits_before_and_after_block_survive(ctx):
    """Edits outside the managed block survive upgrade and uninstall."""
    resource = ctx.resource()
    package_v1_ = ctx.package("v1")
    package_v2_ = ctx.package("v2")
    original = fixture_bytes("startup/custom-code.lua")
    write_startup(resource, original)

    expect_ok(
        ctx.installer.run("install", resource, package_v1_.path, startup=True),
        "install before unrelated edits",
    )
    prefix = b"-- added by the user before the block\r\n"
    suffix = b"\r\n-- added by the user after the block\nlocal after = true"
    edited = prefix + read_startup(resource) + suffix
    startup_path(resource).write_bytes(edited)

    expect_ok(
        ctx.installer.run("upgrade", resource, package_v2_.path, startup=True),
        "upgrade after unrelated edits",
    )
    upgraded = read_startup(resource)
    assert upgraded.startswith(prefix), "User prefix was not preserved"
    assert suffix in upgraded, "User suffix was not preserved"
    assert original in upgraded, "Original startup bytes were not preserved"
    assert "mcp-reaper" in upgraded.decode("utf-8", "replace").lower() or \
        "mcp_reaper" in upgraded.decode("utf-8", "replace").lower(), upgraded

    expect_ok(ctx.installer.run("uninstall", resource), "uninstall after unrelated edits")
    expected = prefix + original + suffix
    assert_startup_unchanged(resource, expected, "uninstall after unrelated edits")


def assert_managed_startup_tamper_conflicts(ctx, transform, label):
    """An installed receipt makes a damaged or duplicated block an expected marker."""
    resource = ctx.resource()
    package_v1_ = ctx.package("v1")
    package_v2_ = ctx.package("v2")
    expect_ok(
        ctx.installer.run("install", resource, package_v1_.path, startup=True),
        f"install before {label}",
    )
    original = read_startup(resource)
    tampered = transform(original)
    assert tampered != original, f"{label}: fixture did not change the startup file"
    startup_path(resource).write_bytes(tampered)
    before = tree_snapshot(resource)

    expect_conflict(
        ctx.installer.run("upgrade", resource, package_v2_.path, startup=True),
        label,
    )
    assert_startup_unchanged(resource, tampered, label)
    assert_payload(resource, package_v1_)
    receipts = find_receipts(resource)
    if receipts:
        for path, receipt in receipts:
            assert receipt["package_version"] == package_v1_.version, (path, receipt)
    assert not (resource / "Scripts/mcp-reaper/mcp_reaper_module_c.lua").exists()
    assert_tree_equal(
        without_receipts(before), without_receipts(tree_snapshot(resource)),
        f"{label} refusal",
    )


@case
def duplicate_managed_markers_conflict(ctx):
    """Two managed blocks are a conflict; the managed tree stays byte-identical."""
    assert_managed_startup_tamper_conflicts(
        ctx, lambda block: block + block, "duplicate managed markers",
    )


@case
def edited_managed_marker_conflicts(ctx):
    """A damaged marker is a conflict and is not repaired or duplicated."""
    assert_managed_startup_tamper_conflicts(
        ctx, tamper_marker, "edited managed marker",
    )


@case
def edited_managed_payload_conflicts(ctx):
    """Markers with changed block content are refused instead of silently replaced."""
    assert_managed_startup_tamper_conflicts(
        ctx, tamper_payload, "edited managed payload",
    )


@case
def scripts_symlink_escape_conflicts(ctx):
    """A Scripts symlink cannot redirect package writes outside the resource root."""
    resource = ctx.resource()
    package = ctx.package("v1")
    outside = ctx.directory("outside")
    sentinel = outside / "sentinel.txt"
    write_bytes(sentinel, b"outside sentinel\n")
    os.symlink(outside, resource / "Scripts", target_is_directory=True)
    before = tree_snapshot(outside)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=True),
        "Scripts symlink escape",
    )
    assert_tree_equal(before, tree_snapshot(outside), "Scripts symlink escape")
    assert not (outside / "mcp-reaper").exists(), "Installer wrote through a symlink"
    assert_startup_absent(resource, "Scripts symlink escape")


@case
def managed_directory_symlink_escape_conflicts(ctx):
    """A symlinked managed destination directory is refused."""
    resource = ctx.resource()
    package = ctx.package("v1")
    (resource / "Scripts").mkdir(parents=True, exist_ok=True)
    outside = ctx.directory("outside")
    sentinel = outside / "sentinel.txt"
    write_bytes(sentinel, b"outside sentinel\n")
    os.symlink(outside, resource / "Scripts" / "mcp-reaper", target_is_directory=True)
    before = tree_snapshot(outside)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=False),
        "managed directory symlink escape",
    )
    assert_tree_equal(before, tree_snapshot(outside), "managed directory symlink escape")
    assert not any((outside / Path(destination).name).exists() for destination in package.payload)
    assert not find_receipts(resource), "A refused symlink install left a receipt"


@case
def startup_symlink_escape_conflicts(ctx):
    """A symlinked __startup.lua cannot be followed outside the resource root."""
    resource = ctx.resource()
    package = ctx.package("v1")
    outside = ctx.directory("outside")
    target = outside / "startup.lua"
    original = b"-- outside startup sentinel\n"
    write_bytes(target, original)
    (resource / "Scripts").mkdir(parents=True, exist_ok=True)
    os.symlink(target, resource / "Scripts" / "__startup.lua")
    before = tree_snapshot(outside)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=True),
        "startup symlink escape",
    )
    assert_tree_equal(before, tree_snapshot(outside), "startup symlink escape")
    assert (resource / "Scripts" / "__startup.lua").is_symlink(), "Startup symlink was replaced"
    assert not find_receipts(resource), "A refused symlink install left a receipt"


@case
def upgrade_retires_modules(ctx):
    """Upgrade removes an unchanged retired module and uninstall restores startup."""
    resource = ctx.resource()
    package_v1_ = ctx.package("v1")
    package_v2_ = ctx.package("v2")
    original = fixture_bytes("startup/custom-code.lua")
    write_startup(resource, original)

    expect_ok(
        ctx.installer.run("install", resource, package_v1_.path, startup=True),
        "install v1 for retirement",
    )
    retired = destination_path(resource, "Scripts/mcp-reaper/mcp_reaper_module_b.lua")
    assert retired.is_file()

    expect_ok(
        ctx.installer.run("upgrade", resource, package_v2_.path, startup=True),
        "upgrade retiring a module",
    )
    assert not retired.exists(), "Upgrade left a retired owned module"
    assert_payload(resource, package_v2_)
    _path, receipt = assert_receipt(package_v2_, resource, startup=True)
    owned = {normalize_rel(item["path"]) for item in receipt["owned_files"]}
    assert "Scripts/mcp-reaper/mcp_reaper_module_b.lua" not in owned, owned
    assert_supported_startup(resource, package_v2_, original, "startup after upgrade")

    expect_ok(ctx.installer.run("uninstall", resource), "uninstall v2")
    assert_payload_absent(resource, package_v2_)
    assert_startup_unchanged(resource, original, "uninstall v2 startup")
    assert not retired.exists(), "Uninstall resurrected a retired module"


@case
def startup_opt_out_restores_original(ctx):
    """An explicit opt-out removes only the managed block and keeps owned files."""
    resource = ctx.resource()
    package = ctx.package("v1")
    original = fixture_bytes("startup/bom-crlf.lua")
    write_startup(resource, original, mode=0o640)

    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "opt-in before opt-out",
    )
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=False),
        "explicit startup opt-out",
    )
    assert_startup_unchanged(resource, original, "startup opt-out")
    if os.name == "posix":
        assert (startup_path(resource).stat().st_mode & 0o777) == 0o640, "Opt-out changed mode"
    assert_payload(resource, package)
    _path, receipt = assert_receipt(package, resource, startup=None)
    assert receipt["startup"]["original_file"] == "present"


@case
def modified_owned_file_blocks_upgrade(ctx):
    """A changed owned file refuses upgrade before any partial rewrite."""
    resource = ctx.resource()
    package_v1_ = ctx.package("v1")
    package_v2_ = ctx.package("v2")
    expect_ok(
        ctx.installer.run("install", resource, package_v1_.path, startup=False),
        "install before modified-file upgrade",
    )
    entry = destination_path(resource, package_v1_.entry)
    modified = entry.read_bytes() + b"\n-- local edit\n"
    entry.write_bytes(modified)
    before = tree_snapshot(resource)

    expect_conflict(
        ctx.installer.run("upgrade", resource, package_v2_.path, startup=False),
        "upgrade over a modified owned file",
    )
    assert entry.read_bytes() == modified, "Modified owned file was overwritten"
    assert_tree_equal(without_receipts(before), without_receipts(tree_snapshot(resource)), "modified-file upgrade refusal")
    assert not (resource / "Scripts/mcp-reaper/mcp_reaper_module_c.lua").exists()

    # Restoring the recorded bytes must let the upgrade proceed.
    entry.write_bytes(read_original_entry(package_v1_))
    expect_ok(
        ctx.installer.run("upgrade", resource, package_v2_.path, startup=False),
        "upgrade after restoring the owned file",
    )
    assert_payload(resource, package_v2_)
    assert_receipt(package_v2_, resource, startup=None)


def read_original_entry(package):
    return package.payload[package.entry][0]


@case
def uninstall_preserves_modified_owned_file(ctx):
    """Uninstall never deletes a user-modified owned file."""
    resource = ctx.resource()
    package = ctx.package("v1")
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=False),
        "install before modified-file uninstall",
    )
    module = destination_path(resource, "Scripts/mcp-reaper/mcp_reaper_module_b.lua")
    original = module.read_bytes()
    modified = original + b"\n-- local edit\n"
    module.write_bytes(modified)

    result = ctx.installer.run("uninstall", resource)
    if result.returncode == 0:
        payload = result.payload or {}
        preserved = payload.get("preserved") or []
        assert (
            "Scripts/mcp-reaper/mcp_reaper_module_b.lua" in preserved
            or module.is_file()
        ), f"Uninstall did not report the preserved file\n{result.describe()}"
    else:
        expect_conflict(result, "uninstall modified owned file")
    assert module.read_bytes() == modified, "Uninstall deleted a modified owned file"
    # It is not ours to delete even after a later retry or repair.
    ctx.installer.run("uninstall", resource)
    assert module.read_bytes() == modified, "A repeated uninstall deleted a modified owned file"


@case
def unowned_managed_block_conflicts(ctx):
    """A managed-shaped block without a receipt cannot be claimed."""
    source = ctx.directory("block-source")
    package = ctx.package("v1")
    expect_ok(
        ctx.installer.run("install", source, package.path, startup=True),
        "create a reference managed block",
    )
    block = read_startup(source)
    resource = ctx.resource()
    write_startup(resource, block)
    before = tree_snapshot(resource)

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=True),
        "install over an unowned managed block",
    )
    assert_startup_unchanged(resource, block, "unowned managed block")
    assert_payload_absent(resource, package)
    assert_tree_equal(
        without_receipts(before), without_receipts(tree_snapshot(resource)),
        "unowned managed block refusal",
    )


@case
def deleted_owned_file_does_not_block_uninstall(ctx):
    """A missing owned file is not recreated or treated as an unrelated file."""
    resource = ctx.resource()
    package = ctx.package("v1")
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=False),
        "install before deleting an owned file",
    )
    deleted = destination_path(resource, "Scripts/mcp-reaper/mcp_reaper_module_b.lua")
    deleted.unlink()
    user_file = resource / "Scripts" / "user-notes.lua"
    write_bytes(user_file, b"return 'user file'\n")

    expect_ok(ctx.installer.run("uninstall", resource), "uninstall with a deleted owned file")
    assert not deleted.exists(), "Uninstall recreated a deleted owned file"
    assert user_file.read_bytes() == b"return 'user file'\n", "Unattributed file was removed"
    assert not find_receipts(resource), "Uninstall left a receipt"


@case
def modified_retired_module_is_preserved(ctx):
    """A modified module retired by upgrade is preserved and reported."""
    resource = ctx.resource()
    package_v1_ = ctx.package("v1")
    package_v2_ = ctx.package("v2")
    expect_ok(
        ctx.installer.run("install", resource, package_v1_.path, startup=False),
        "install before modifying a retired module",
    )
    retired = destination_path(resource, "Scripts/mcp-reaper/mcp_reaper_module_b.lua")
    modified = retired.read_bytes() + b"\n-- local retired edit\n"
    retired.write_bytes(modified)

    result = expect_ok(
        ctx.installer.run("upgrade", resource, package_v2_.path, startup=False),
        "upgrade with a modified retired module",
    )
    payload = result.payload or {}
    preserved = payload.get("preserved") or []
    assert (
        "Scripts/mcp-reaper/mcp_reaper_module_b.lua" in preserved
        or retired.is_file()
    ), f"Upgrade did not report the preserved retired module\n{result.describe()}"
    assert retired.read_bytes() == modified, "Upgrade deleted a modified retired module"
    assert_payload(resource, package_v2_)
    _path, receipt = assert_receipt(package_v2_, resource, startup=None)
    owned = {normalize_rel(item["path"]) for item in receipt["owned_files"]}
    assert "Scripts/mcp-reaper/mcp_reaper_module_b.lua" not in owned, owned


@case
def failed_rename_rolls_back(ctx):
    """A destination collision fails cleanly without a partial committed install."""
    resource = ctx.resource()
    package = ctx.package("v1")
    collision = destination_path(resource, "Scripts/mcp-reaper/mcp_reaper_module_b.lua")
    collision.mkdir(parents=True)
    sentinel = collision / "sentinel.txt"
    write_bytes(sentinel, b"directory sentinel\n")

    expect_conflict(
        ctx.installer.run("install", resource, package.path, startup=True),
        "install with a destination directory collision",
    )
    assert sentinel.read_bytes() == b"directory sentinel\n", "Collision sentinel changed"
    assert not destination_path(resource, package.entry).exists(), (
        "A failed install left committed payload files"
    )
    assert_startup_absent(resource, "failed destination collision")
    assert_conflict_receipt_or_absent(resource)

    shutil.rmtree(collision)
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "install after clearing the destination collision",
    )
    assert_payload(resource, package)
    assert_receipt(package, resource, startup=True)


def prepare_interrupted_install(ctx, *, startup=False, original=None, resource=None):
    resource = resource or ctx.resource()
    package = ctx.package("v1")
    if original is not None:
        write_startup(resource, original, mode=0o640)
    result = ctx.installer.run(
        "install", resource, package.path, startup=startup,
        env={"PYTHONPATH": str(FIXTURES / "interrupt"), "PYTHONDONTWRITEBYTECODE": "1",
             "TEST_INSTALL_INTERRUPT": "after_replace:mcp_reaper_bridge.lua:1"},
    )
    assert result.returncode == 86, result.describe()
    journals = list((resource / ".mcp-reaper" / "transactions").glob("*/transaction.json"))
    assert len(journals) == 1, (
        "The interrupted install left no recoverable transaction journal\n"
        + result.describe()
    )
    return resource, package, journals[0]


@case
def interrupted_install_resumes(ctx):
    """A recorded interrupted transaction resumes only after normal validation."""
    original = fixture_bytes("startup/custom-code.lua")
    resource, package, _ = prepare_interrupted_install(ctx, startup=True, original=original)
    assert_startup_unchanged(resource, original, "interrupted startup preimage")
    status = expect_ok(ctx.installer.run("status", resource), "status before resume").payload
    assert status["pending_transactions"] == 1 and not status["installed"], status
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=True),
        "resume an interrupted rename sequence",
    )
    assert_payload(resource, package)
    assert_receipt(package, resource, startup=True)
    assert_supported_startup(resource, package, original, "resume interrupted install")
    expect_ok(ctx.installer.run("uninstall", resource), "uninstall after interrupted resume")
    assert_payload_absent(resource, package)
    assert_startup_unchanged(resource, original, "uninstall after interrupted resume")


if os.name == "nt":
    @case
    def long_windows_resource_is_blocked_before_staging(ctx):
        """A valid resource path cannot fit a journal's 64-hex stage on Win32."""
        resource = ctx.resource("long-" + "x" * max(16, 174 - len(str(ctx.temp))))
        planned_stage = resource / ".mcp-reaper/transactions" / ("0" * 32) / "staging" / ("0" * 64)
        assert len(str(resource / "Scripts/mcp-reaper/mcp_reaper_bridge.lua")) < 260
        assert len(str(planned_stage)) >= 260
        package = ctx.package("v1")
        before = tree_snapshot(resource, include_dirs=True)
        for options in (["--dry-run"], []):
            result = expect_conflict(ctx.installer.run(
                "install", resource, package.path, startup=True, extra=options),
                "install when the resource fits but its stage path does not")
            assert result.returncode == 2, result.describe()
            assert result.payload["blocked"] and "MAX_PATH" in result.payload["reason"], result.describe()
            assert_tree_equal(before, tree_snapshot(resource, include_dirs=True), "long resource preflight")


@case
def interrupted_install_rejects_tampered_target(ctx):
    """A late preimage conflict leaves all earlier destinations untouched."""
    resource, package, _ = prepare_interrupted_install(ctx, startup=True)
    target = destination_path(resource, "Scripts/mcp-reaper/mcp_reaper_module_b.lua")
    write_bytes(target, b"-- local edit after interruption\n")
    before = tree_snapshot(resource, include_dirs=True)
    expect_conflict(ctx.installer.run("recover", resource), "recover after a late target changed")
    expect_conflict(ctx.installer.run("install", resource, package.path, startup=True),
                    "retry after a late target changed")
    assert_tree_equal(before, tree_snapshot(resource, include_dirs=True), "late preimage conflict")


@case
def interrupted_recover_command(ctx):
    """The public recover command commits a complete interrupted transaction."""
    resource, package, _ = prepare_interrupted_install(ctx)
    result = expect_ok(ctx.installer.run("recover", resource), "recover an interrupted transaction").payload
    assert result["action"] == "recover" and len(result["outcomes"]) == 1, result
    assert_payload(resource, package)
    assert_receipt(package, resource, startup=None)
    expect_ok(ctx.installer.run("uninstall", resource), "uninstall after recover")
    assert_payload_absent(resource, package)


@case
def copied_transaction_cannot_replay(ctx):
    """A copied transaction is rejected even when every destination matches."""
    source, package, _ = prepare_interrupted_install(ctx, startup=True)
    copy = ctx.temp / "copied-resource"
    shutil.copytree(source, copy)
    before_source = tree_snapshot(source, include_dirs=True)
    before_copy = tree_snapshot(copy, include_dirs=True)
    refusal = expect_conflict(ctx.installer.run("recover", copy), "recover a copied journal").payload
    assert "identity" in refusal["reason"], refusal
    assert_tree_equal(before_source, tree_snapshot(source, include_dirs=True), "source of copied journal")
    assert_tree_equal(before_copy, tree_snapshot(copy, include_dirs=True), "copied journal resource")
    expect_ok(ctx.installer.run("recover", source), "recover on the originating resource")
    assert_payload(source, package)


@case
def invalid_transaction_stage_or_receipt_never_replays(ctx):
    """Reject substituted stage paths/types, receipt images and destinations atomically."""
    outside = ctx.temp / "outside.lua"
    for kind in ("stage-name", "stage-link", "stage-hardlink", "stage-mode",
                 "journal-link", "receipt-target", "receipt-preimage", "unowned"):
        resource, package, journal = prepare_interrupted_install(ctx, startup=True, resource=ctx.resource(kind))
        transaction = json.loads(journal.read_text(encoding="utf-8"))
        row = transaction["files"]["Scripts/mcp-reaper/mcp_reaper_module_b.lua"]
        staged = journal.parent / "staging" / row["stage"]
        outside_bytes = staged.read_bytes()
        write_bytes(outside, outside_bytes)
        outside.chmod(0o600)
        if kind == "stage-name":
            row["stage"] = "../../../../../outside.lua"
        elif kind == "stage-link":
            staged.unlink()
            staged.symlink_to(outside)
        elif kind == "stage-hardlink":
            staged.unlink()
            os.link(outside, staged)
        elif kind == "stage-mode":
            if os.name == "nt":
                continue
            staged.chmod(0o644)
        elif kind == "journal-link":
            external_journal = ctx.temp / "outside-journal.json"
            journal.rename(external_journal)
            journal.symlink_to(external_journal)
        elif kind in {"receipt-target", "receipt-preimage"}:
            target = transaction["main"]["after"]
            foreign = json.loads(target["data"])
            foreign["install_id"] = "some-other-install"
            transaction["main"]["after" if kind == "receipt-target" else "before"] = {
                **target, "data": json.dumps(foreign)}
        else:
            transaction["files"]["Scripts/mcp-reaper/unowned.lua"] = row
        if kind in {"stage-name", "receipt-target", "receipt-preimage", "unowned"}:
            journal.write_text(json.dumps(transaction), encoding="utf-8")
        before = tree_snapshot(resource, include_dirs=True)
        expect_conflict(ctx.installer.run("recover", resource), f"reject {kind}")
        assert_tree_equal(before, tree_snapshot(resource, include_dirs=True), kind)
        assert outside.read_bytes() == outside_bytes


@case
def dry_run_never_creates_or_recovers_state(ctx):
    """Both CLI previews leave pristine and interrupted resource trees identical."""
    pristine = ctx.resource("pristine")
    package = ctx.package("v1")
    before = tree_snapshot(pristine, include_dirs=True)
    install = expect_ok(ctx.installer.run("install", pristine, package.path, startup=True,
                                          extra=["--dry-run"]), "dry-run pristine install").payload
    assert install["dry_run"] and install["writes"], install
    refusal = expect_conflict(ctx.installer.run("uninstall", pristine, extra=["--dry-run"]),
                              "dry-run pristine uninstall").payload
    assert refusal["dry_run"] and refusal["reason"] == "not_installed", refusal
    assert_tree_equal(before, tree_snapshot(pristine, include_dirs=True), "pristine previews")

    original = fixture_bytes("startup/bom-crlf.lua")
    for action in ("install", "upgrade", "uninstall"):
        resource, package, _ = prepare_interrupted_install(
            ctx, startup=True, original=original, resource=ctx.resource(action))
        before = tree_snapshot(resource, include_dirs=True)
        result = expect_conflict(ctx.installer.run(
            action, resource, package.path if action != "uninstall" else None,
            extra=["--dry-run"]), f"{action} preview with pending recovery").payload
        assert result["reason"] == "pending_recovery" and result["pending_transactions"] == 1, result
        state = expect_ok(ctx.installer.run("status", resource), "status after preview").payload
        assert state["installed"] is False and state["pending_transactions"] == 1, state
        assert_tree_equal(before, tree_snapshot(resource, include_dirs=True), f"{action} interrupted preview")
        expect_ok(ctx.installer.run("recover", resource), "explicit recovery after previews")
        assert_supported_startup(resource, package, original, f"{action} recovery after preview")


@case
def receipt_only_uninstall(ctx):
    """Missing or modified-only files do not leave a stale ownership receipt."""
    package = ctx.package("v1")
    for scenario in ("absent", "modified"):
        resource = ctx.resource(scenario)
        expect_ok(ctx.installer.run("install", resource, package.path), f"install for {scenario}")
        for relative in package.payload:
            path = destination_path(resource, relative)
            if scenario == "absent":
                path.unlink()
            else:
                path.write_bytes(b"-- locally modified\n")
        if scenario == "absent":
            (resource / "Scripts/mcp-reaper").rmdir()
            (resource / "Scripts").rmdir()
        result = expect_ok(ctx.installer.run("uninstall", resource), f"uninstall {scenario}").payload
        assert result["removed"] == [] and result["unchanged"] is False, result
        assert set(result["preserved"]) == (set(package.payload) if scenario == "modified" else set()), result
        status = expect_ok(ctx.installer.run("status", resource), "status after receipt-only removal").payload
        assert status["installed"] is False and status["receipt"] is None, status
        retry = expect_conflict(ctx.installer.run("uninstall", resource), "already uninstalled").payload
        assert retry["reason"] == "not_installed", retry
        if scenario == "modified":
            for path in package.payload:
                assert destination_path(resource, path).read_bytes() == b"-- locally modified\n"


@case
def competing_installers_same_package(ctx):
    """Two simultaneous installers leave one complete, serialized result."""
    resource = ctx.resource()
    package = ctx.package("v1-large", extra_modules=48)
    first_process, first_command = ctx.installer.start(
        "install", resource, package.path, startup=True,
    )
    second_process, second_command = ctx.installer.start(
        "install", resource, package.path, startup=True,
    )
    first_out, first_err = first_process.communicate(timeout=180)
    second_out, second_err = second_process.communicate(timeout=180)
    first = Result(first_command, first_process.returncode, first_out, first_err)
    second = Result(second_command, second_process.returncode, second_out, second_err)

    assert 0 in {first.returncode, second.returncode}, (
        "Neither competing installer succeeded\n"
        + first.describe() + "\n" + second.describe()
    )
    for result in (first, second):
        if result.returncode != 0:
            expect_conflict(result, "competing installer")
    assert_payload(resource, package)
    assert_receipt(package, resource, startup=True)
    data = read_startup(resource)
    assert data and data.count(Path(package.entry).name.encode()) >= 1, "No entry load remains"
    leftovers = [
        path for path in resource.rglob("*")
        if path.is_file() and (
            path.name.startswith(".tmp") or "staging" in path.name.lower()
        )
    ]
    assert not leftovers, f"A staging file was left behind: {leftovers[:5]}"

    expect_ok(ctx.installer.run("status", resource), "status after competing installers")
    expect_ok(ctx.installer.run("uninstall", resource), "uninstall after competing installers")
    assert_payload_absent(resource, package)
    assert_startup_absent(resource, "uninstall after competing installers")


@case
def competing_installers_different_versions(ctx):
    """Concurrent v1 install and v2 install cannot produce a mixed tree."""
    resource = ctx.resource()
    package_v1_ = ctx.package("v1-large", extra_modules=32)
    package_v2_ = ctx.package("v2")
    first_process, first_command = ctx.installer.start(
        "install", resource, package_v1_.path, startup=True,
    )
    second_process, second_command = ctx.installer.start(
        "install", resource, package_v2_.path, startup=True,
    )
    first_out, first_err = first_process.communicate(timeout=180)
    second_out, second_err = second_process.communicate(timeout=180)
    first = Result(first_command, first_process.returncode, first_out, first_err)
    second = Result(second_command, second_process.returncode, second_out, second_err)
    assert 0 in {first.returncode, second.returncode}, (
        "Neither concurrent version install succeeded\n"
        + first.describe() + "\n" + second.describe()
    )
    for result in (first, second):
        if result.returncode != 0:
            expect_conflict(result, "concurrent version install")

    _path, receipt = read_receipt(resource)
    version = receipt["package_version"]
    winner = package_v1_ if version == package_v1_.version else package_v2_
    assert version in {package_v1_.version, package_v2_.version}, receipt
    assert_payload(resource, winner)
    assert_receipt(winner, resource, startup=True)
    loser = package_v2_ if winner is package_v1_ else package_v1_
    for destination in loser.payload:
        if destination not in winner.payload:
            path = destination_path(resource, destination)
            assert not path.exists(), f"Concurrent install left a mixed-tree file: {path}"
    assert read_startup(resource), "Concurrent version install left no startup"


@case
def canonical_resource_alias(ctx):
    """A symlinked resource alias resolves to the same installation."""
    real = ctx.resource("real-resource")
    package = ctx.package("v1")
    expect_ok(
        ctx.installer.run("install", real, package.path, startup=False),
        "install through the real resource path",
    )
    _path, receipt = read_receipt(real)
    alias = ctx.temp / "resource-alias"
    os.symlink(real, alias, target_is_directory=True)

    status = expect_ok(
        ctx.installer.run("status", alias), "status through a resource symlink",
    )
    payload = status.payload
    if payload:
        for field in ("install_id", "resource_identity", "package_version"):
            if field in payload:
                expected = receipt[field]
                assert payload[field] == expected, (field, payload, receipt)

    expect_ok(
        ctx.installer.run("uninstall", alias), "uninstall through a resource symlink",
    )
    assert_payload_absent(real, package)
    assert not find_receipts(real)


@case
def foreign_receipt_identity_conflicts(ctx):
    """A receipt belonging to another resource identity is not trusted."""
    resource = ctx.resource()
    package = ctx.package("v1")
    expect_ok(
        ctx.installer.run("install", resource, package.path, startup=False),
        "install before foreign receipt identity",
    )
    receipt_path, receipt = read_receipt(resource)
    receipt["resource_identity"] = "0" * 64
    receipt["install_id"] = "foreign-install"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    before = tree_snapshot(resource)

    result = ctx.installer.run("upgrade", resource, ctx.package("v2").path, startup=False)
    expect_conflict(result, "foreign receipt identity upgrade")
    assert_tree_equal(without_receipts(before), without_receipts(tree_snapshot(resource)), "foreign receipt refusal")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--helper", type=Path, default=DEFAULT_HELPER,
                        help="Path to install-bridge.py")
    parser.add_argument("--filter", help="Only run cases whose name contains this text")
    parser.add_argument("--verbose", action="store_true", help="Print every helper invocation")
    parser.add_argument("--keep-failures", action="store_true",
                        help="Retain the temporary directory for failures")
    parser.add_argument("--require-helper", action="store_true",
                        help="Fail instead of skipping when install-bridge.py is absent")
    args = parser.parse_args()

    helper = args.helper.resolve()
    if not helper.is_file():
        print(f"SKIP: installer helper is not implemented yet: {helper}")
        print("Needed interface:")
        print("  install --resource-dir DIR --payload PAYLOAD_DIR [--manifest PACKAGE.json] [--startup|--no-startup]")
        print("  uninstall/status/recover --resource-dir DIR")
        print("  JSON output; non-zero exit and a conflict result for refusals")
        return 2 if args.require_helper else 0

    try:
        installer = Installer(helper, verbose=args.verbose)
        installer.validate()
    except (InterfaceError, subprocess.TimeoutExpired) as error:
        print(f"FAIL: installer interface is incomplete\n{error}", file=sys.stderr)
        return 2

    selected = [function for function in CASES
                if not args.filter or args.filter.lower() in function.__name__.lower()]
    if not selected:
        print(f"No cases match {args.filter!r}", file=sys.stderr)
        return 2

    passed = []
    failed = []
    skipped = []
    kept = []
    for function in selected:
        title = (function.__doc__ or function.__name__).strip().splitlines()[0]
        # Keep Windows stage paths inside the legacy MAX_PATH limit: the stage
        # name is a 64-character digest below a transaction id.
        prefix = "mra-" if os.name == "nt" else f"mcp-reaper-install-{function.__name__}-"
        temporary = tempfile.mkdtemp(prefix=prefix)
        context = Context(installer, temporary, verbose=args.verbose)
        try:
            function(context)
        except SkipTest as error:
            skipped.append((function.__name__, str(error)))
            print(f"SKIP {function.__name__}: {error}")
        except Exception as error:  # noqa: BLE001 - report every conformance failure
            failed.append((function.__name__, error))
            print(f"FAIL {function.__name__}: {title}")
            if args.verbose:
                traceback.print_exc()
            else:
                print(f"     {type(error).__name__}: {error}")
            if args.keep_failures:
                kept.append(temporary)
                print(f"     retained: {temporary}")
        else:
            passed.append(function.__name__)
            print(f"PASS {function.__name__}: {title}")
        finally:
            if temporary not in kept:
                shutil.rmtree(temporary, ignore_errors=True)

    print()
    print(
        f"{len(passed)} passed, {len(failed)} failed, {len(skipped)} skipped "
        f"({len(selected)} cases)"
    )
    if failed:
        print("Failures:", ", ".join(name for name, _error in failed))
    if skipped:
        for name, reason in skipped:
            print(f"Skipped {name}: {reason}")
    if kept:
        print("Retained directories:", ", ".join(kept))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
