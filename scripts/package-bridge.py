#!/usr/bin/env python3
"""Build the ReaPack (or native ReaperPkg) bridge package and companion record.

The packager discovers every Lua module in ``bridge/`` at run time.  It refuses
ambiguous or unsafe names, verifies that every referenced module exists, records
the per-target server archive as the companion executable and, when the pinned
``reapack-index`` is available, generates and inspects a real ReaPack index.

Outputs (under ``--output``):

* ``reapack-<version>/``                generated ReaPack repository tree
* ``mcp-reaper-<target>.bridge-reapack.tar.gz``
* ``mcp-reaper-<target>.bridge-package.json``   package.schema.json input
* ``mcp-reaper-<target>.bridge-companion.json`` companion/worker identity
* ``mcp-reaper-<target>.bridge-package-manifest.json``

A missing indexer or companion archive is reported as an explicit prerequisite
block.  ``--strict`` turns either block into a non-zero exit without inventing
signing, index or worker evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ElementTree


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "mcp-reaper"
ENTRY = "mcp_reaper_bridge.lua"
CATEGORY = "mcp-reaper"
DESTINATION_PREFIX = f"Scripts/{CATEGORY}"
PINNED_INDEXER_VERSION = "1.2.6"
WORKER_PROTOCOL = 1
WORKER_MANIFEST_NAME = "artifact-worker.json"
WORKER_MANIFEST_KIND = "mcp-reaper-artifact-worker"
WORKER_EXECUTABLE_NAMES = {"mcp-reaper", "mcp-reaper-worker", "mcp-reaper.exe", "mcp-reaper-worker.exe"}
BUILD_IDENTITY_MARKER = b"MCP_REAPER_BUILD_IDENTITY_V1\n"
BRIDGE_MANIFEST_MARKER = b"MCP_REAPER_BRIDGE_MANIFEST_V1\n"
BUILD_IDENTITY_MAX = 16 * 1024
BUILD_IDENTITY_KIND = "git-worktree-sha256-v2"
TARGETS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
)
REAPERPKG_PLATFORMS = {
    "x86_64-unknown-linux-gnu": {
        "prefix": "os_linux_x86_64",
        "executable": "mcp-reaper",
        "package_executable": "mcp-reaper",
        "extension_name": "reaper_mcp_reaper.so",
        "extension_artifact": "bootstrap.so",
        "extension_target": "x86_64-unknown-linux-gnu",
        "posix": True,
    },
    "aarch64-unknown-linux-gnu": {
        "prefix": "os_linux_aarch64",
        "executable": "mcp-reaper",
        "package_executable": "mcp-reaper",
        "extension_name": "reaper_mcp_reaper.so",
        "extension_artifact": "bootstrap.so",
        "extension_target": "aarch64-unknown-linux-gnu",
        "posix": True,
    },
    "x86_64-pc-windows-msvc": {
        "prefix": "os_win_x64",
        "executable": "mcp-reaper.exe",
        "package_executable": "mcp-reaper.bin",
        "extension_name": "reaper_mcp_reaper.dll",
        "extension_artifact": "bootstrap.dll",
        "extension_target": "x86_64-pc-windows-msvc",
        "posix": False,
    },
    "aarch64-pc-windows-msvc": {
        "prefix": "os_win_arm64ec",
        "executable": "mcp-reaper.exe",
        "package_executable": "mcp-reaper.bin",
        "extension_name": "reaper_mcp_reaper.dll",
        "extension_artifact": "bootstrap.dll",
        "extension_target": "x86_64-pc-windows-msvc",
        "posix": False,
    },
    "aarch64-apple-darwin": {
        "prefix": "os_mac_arm64",
        "executable": "mcp-reaper",
        "package_executable": "mcp-reaper",
        "extension_name": "reaper_mcp_reaper.dylib",
        "extension_artifact": "bootstrap.dylib",
        "extension_target": "aarch64-apple-darwin",
        "posix": True,
    },
    "x86_64-apple-darwin": {
        "prefix": "os_mac_x86_64",
        "executable": "mcp-reaper",
        "package_executable": "mcp-reaper",
        "extension_name": "reaper_mcp_reaper.dylib",
        "extension_artifact": "bootstrap.dylib",
        "extension_target": "x86_64-apple-darwin",
        "posix": True,
    },
}
REAPERPKG_SUPPORTED_DIRS = {
    "AutomationItems", "ColorThemes", "Cursors", "Data", "Docs", "Effects",
    "FXChains", "KeyMaps", "LangPack", "MenuSets", "MouseMaps", "OSC",
    "presets", "ProjectTemplates", "reaper_www_root", "Scripts",
    "TrackTemplates", "UserPlugins",
}
NAME_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*\.lua$")
REFERENCE_RE = re.compile(r"[\"']([A-Za-z0-9_.-]+\.lua)[\"']")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
DESTINATION_RE = re.compile(r"^(Scripts|Docs)/[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$")
INDEX_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")
INDEX_URL_TOKEN_RE = re.compile(r"\$\w+")
URL_ESCAPE_RE = re.compile(r"%[a-fA-F0-9]{2}")
URL_SEGMENT_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*+,;=:@"
MAX_REAPACK_SOURCE_BYTES = 32 * 1024 * 1024
WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
}


class PackageError(RuntimeError):
    """A package input or output violates the distribution contract."""


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def file_record(path, *, relative=None):
    path = Path(path)
    data = path.read_bytes()
    record = {
        "path": relative if relative is not None else path.name,
        "bytes": len(data),
        "sha256": sha256_bytes(data),
    }
    return record


def package_version(root=ROOT):
    cargo = Path(root) / "Cargo.toml"
    text = cargo.read_text(encoding="utf-8")
    match = re.search(r"(?m)^version\s*=\s*\"([^\"]+)\"", text)
    if not match:
        raise PackageError(f"No package version found in {cargo}")
    return match.group(1)


def _run(arguments, *, cwd=None, env=None, timeout=120):
    result = subprocess.run(
        arguments,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    return result


def source_commit(root=ROOT, supplied=None):
    if supplied:
        commit = supplied.strip().lower()
    else:
        result = _run(["git", "rev-parse", "HEAD"], cwd=root)
        if result.returncode != 0:
            raise PackageError("A 40-character source commit is required when Git is unavailable.")
        commit = result.stdout.strip().lower()
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise PackageError("source_commit must be exactly 40 lowercase hexadecimal characters.")
    return commit


def default_target():
    result = _run(["rustc", "-vV"])
    if result.returncode == 0:
        match = re.search(r"(?m)^host:\s*(\S+)$", result.stdout)
        if match:
            return match.group(1)
    return TARGETS[0]


def _checked_lua_name(name):
    name = str(name)
    if not NAME_RE.fullmatch(name):
        raise PackageError(f"Unsafe or unsupported bridge module name: {name!r}")
    stem = name[:-4]
    if stem.lower() in WINDOWS_RESERVED or stem.split(".")[0].lower() in WINDOWS_RESERVED:
        raise PackageError(f"Bridge module name is reserved on Windows: {name!r}")
    return name


def discover_bridge_files(bridge_dir):
    """Return all Lua modules, sorted, with collision and dependency checks."""
    directory = Path(bridge_dir)
    if not directory.is_dir():
        raise PackageError(f"Bridge directory does not exist: {directory}")
    found = {}
    folded = {}
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.is_symlink():
            raise PackageError(f"Bridge sources must not be symbolic links: {entry.name}")
        if not entry.is_file() or entry.suffix != ".lua":
            continue
        name = _checked_lua_name(entry.name)
        key = unicodedata.normalize("NFKC", name).casefold()
        if key in folded:
            raise PackageError(
                f"Bridge module names collide after case/Unicode normalization: "
                f"{folded[key]!r} and {name!r}"
            )
        folded[key] = name
        found[name] = entry
    if ENTRY not in found:
        raise PackageError(f"Bridge entry {ENTRY!r} is missing from {directory}")

    references = {}
    for name, path in found.items():
        text = path.read_text(encoding="utf-8")
        for referenced in REFERENCE_RE.findall(text):
            if referenced.endswith(".lua"):
                references.setdefault(referenced, set()).add(name)
    missing = sorted(reference for reference in references if reference not in found)
    if missing:
        details = ", ".join(f"{name} -> {sorted(references[name])}" for name in missing)
        raise PackageError(f"Bridge references missing modules: {details}")

    return [found[name] for name in sorted(found)]


def _destination(name, category=CATEGORY):
    destination = f"Scripts/{category}/{name}"
    if not DESTINATION_RE.fullmatch(destination):
        raise PackageError(f"Invalid package destination: {destination!r}")
    return destination


def _normalized_destination(destination):
    if not DESTINATION_RE.fullmatch(destination):
        raise PackageError(f"Invalid package destination: {destination!r}")
    parts = destination.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise PackageError(f"Invalid package destination: {destination!r}")
    if parts[-1].split(".")[0].lower() in WINDOWS_RESERVED:
        raise PackageError(f"Package destination is reserved on Windows: {destination!r}")
    return "/".join(part.casefold() for part in parts)


def _metadata_header(version, author, modules):
    lines = [
        "-- @description mcp-reaper bridge",
        f"-- @version {version}",
        f"-- @author {author}",
        "-- @link https://github.com/n0emo/mcp-reaper",
        "-- @provides",
        f"--   [main=main] {ENTRY}",
    ]
    for module in modules:
        lines.append(f"--   [nomain] {module}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def build_package_metadata(*, version, package_format, author, manifest, bridge_files,
                           server_archive, server_target, source_commit_value,
                           reapack_category=None):
    metadata = {
        "schema_version": 1,
        "name": PACKAGE_NAME,
        "version": version,
        "format": package_format,
        "author": author,
        "manifest": manifest,
        "bridge_files": bridge_files,
        "server_archive": server_archive,
        "server_target": server_target,
        "startup": "separate_opt_in",
        "source_commit": source_commit_value,
    }
    if reapack_category is not None:
        metadata["reapack_category"] = reapack_category
    validate_package_metadata(metadata)
    return metadata


def validate_package_metadata(metadata):
    """Validate the package.schema.json rules used by this producer.

    The repository carries the JSON Schema as the canonical contract.  This
    small validator keeps the offline packager dependency-free while still
    rejecting the same destructive mistakes (duplicate entries, unsafe paths,
    wrong version/commit and an accidentally included second main file).
    """
    required = {
        "schema_version", "name", "version", "format", "author", "manifest",
        "bridge_files", "server_archive", "server_target", "startup", "source_commit",
    }
    allowed = required | {"reapack_category"}
    if set(metadata) - allowed:
        raise PackageError(f"Unknown package metadata fields: {sorted(set(metadata) - allowed)}")
    missing = required - set(metadata)
    if missing:
        raise PackageError(f"Missing package metadata fields: {sorted(missing)}")
    if metadata.get("schema_version") != 1 or metadata.get("name") != PACKAGE_NAME:
        raise PackageError("Package metadata must use schema_version 1 and name mcp-reaper.")
    version = metadata.get("version", "")
    if not VERSION_RE.fullmatch(version):
        raise PackageError(f"Invalid package version: {version!r}")
    if metadata.get("format") not in {"ReaPack", "ReaperPkg"}:
        raise PackageError("Package format must be ReaPack or ReaperPkg.")
    if not isinstance(metadata.get("author"), str) or not 1 <= len(metadata["author"]) <= 128:
        raise PackageError("Package author must be 1-128 characters.")
    if not re.fullmatch(r"[a-f0-9]{40}", str(metadata.get("source_commit", ""))):
        raise PackageError("source_commit must be 40 lowercase hexadecimal characters.")
    if metadata.get("startup") != "separate_opt_in":
        raise PackageError("Packages must opt in to startup changes separately.")
    if metadata.get("server_target") not in TARGETS:
        raise PackageError(f"Unknown server target: {metadata.get('server_target')!r}")

    def check_file(value, field):
        if not isinstance(value, dict) or set(value) != {"path", "bytes", "sha256"}:
            raise PackageError(f"{field} must contain path, bytes and sha256 only.")
        path = value["path"]
        if not isinstance(path, str) or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*(/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)*", path):
            raise PackageError(f"{field}.path is unsafe: {path!r}")
        if not isinstance(value["bytes"], int) or not 0 <= value["bytes"] <= 4294967296:
            raise PackageError(f"{field}.bytes is invalid.")
        if not isinstance(value["sha256"], str) or not SHA256_RE.fullmatch(value["sha256"]):
            raise PackageError(f"{field}.sha256 is invalid.")

    check_file(metadata.get("manifest"), "manifest")
    check_file(metadata.get("server_archive"), "server_archive")

    files = metadata.get("bridge_files")
    if not isinstance(files, list) or not 1 <= len(files) <= 1024:
        raise PackageError("bridge_files must contain 1-1024 entries.")
    destinations = set()
    roles = []
    for index, record in enumerate(files):
        if not isinstance(record, dict) or set(record) != {"source", "destination", "role"}:
            raise PackageError(f"bridge_files[{index}] has invalid fields.")
        check_file(record["source"], f"bridge_files[{index}].source")
        destination = record["destination"]
        normalized = _normalized_destination(destination)
        if normalized in destinations:
            raise PackageError(f"Duplicate or case-folded destination: {destination!r}")
        destinations.add(normalized)
        if record["role"] not in {"bridge_entry", "bridge_module", "documentation"}:
            raise PackageError(f"bridge_files[{index}] has an invalid role.")
        roles.append(record["role"])
    if roles.count("bridge_entry") != 1:
        raise PackageError("Exactly one bridge_entry file is required.")
    if not any(record["role"] == "bridge_module" for record in files):
        raise PackageError("At least one bridge_module file is required.")
    if metadata["format"] == "ReaPack":
        category = metadata.get("reapack_category")
        if not isinstance(category, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", category):
            raise PackageError("ReaPack packages require a simple reapack_category.")
    elif "reapack_category" in metadata:
        raise PackageError("ReaperPkg metadata must not carry reapack_category.")
    return metadata


def _indexer_command(indexer):
    resolved = shutil.which(os.fspath(indexer))
    path = Path(resolved or indexer).expanduser().resolve()
    if os.name == "nt":
        suffix = path.suffix.casefold()
        if suffix in (".bat", ".cmd"):
            raise PackageError(
                "A Windows batch wrapper cannot safely receive literal indexer arguments; "
                "provide the native executable or its Python (.py) or Ruby (.rb) entry point.")
        if suffix == ".py":
            return [sys.executable, str(path)]
        if suffix == ".rb":
            ruby = shutil.which("ruby.exe")
            if not ruby:
                raise PackageError("The Ruby indexer entry point requires a native ruby.exe.")
            return [ruby, str(path)]
    return [str(path)]


def _read_index_version(command):
    try:
        result = _run([*command, "--version"])
    except OSError as error:
        return None, str(error)[:1024]
    if result.returncode != 0:
        return None, (result.stderr or result.stdout).strip()[:1024]
    match = INDEX_VERSION_RE.search(result.stdout + result.stderr)
    return (match.group(1) if match else None), (result.stdout or result.stderr).strip()[:1024]


def _git_staging_repo(repo):
    commands = (
        ["git", "init", "-q"],
        ["git", "config", "user.name", "mcp-reaper package"],
        ["git", "config", "user.email", "package@mcp-reaper.local"],
        ["git", "add", "-A"],
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "ReaPack package source"],
    )
    for command in commands:
        result = _run(command, cwd=repo)
        if result.returncode != 0:
            raise PackageError(f"Could not prepare the ReaPack source repository: {result.stderr.strip()}")


def _validate_generated_entry(path, *, entry, modules, version):
    text = Path(path).read_text(encoding="utf-8")
    if not re.search(rf"(?m)^-- @version {re.escape(version)}\s*$", text):
        raise PackageError("Generated bridge entry is missing its exact @version tag.")
    if not re.search(rf"(?m)^--   \[main=main\] {re.escape(entry)}\s*$", text):
        raise PackageError("Generated bridge entry must list itself as [main=main].")
    listed = set(re.findall(r"(?m)^--   \[nomain\] ([A-Za-z0-9_-][A-Za-z0-9._-]*\.lua)\s*$", text))
    if listed != set(modules):
        missing = sorted(set(modules) - listed)
        extra = sorted(listed - set(modules))
        raise PackageError(
            f"Generated @provides list is incomplete (missing={missing}, extra={extra})."
        )


def _validate_index(index_path, *, entry, modules, version, category_name=CATEGORY):
    try:
        tree = ElementTree.parse(index_path)
    except (ElementTree.ParseError, OSError, LookupError, ValueError) as error:
        # expat reports unknown encodings as LookupError and unsupported
        # multi-byte encodings such as shift_jis as ValueError.
        raise PackageError(f"ReaPack index is not valid XML: {error}") from error
    root = tree.getroot()
    if root.tag != "index" or root.get("version") != "1":
        raise PackageError("ReaPack index must have root <index version=\"1\">.")
    categories = root.findall("category")
    if len(categories) != 1:
        raise PackageError("ReaPack index must contain exactly one bridge category.")
    category = categories[0].get("name")
    if category != category_name:
        raise PackageError(f"ReaPack package category is {category!r}, expected {category_name!r}.")
    packages = categories[0].findall("reapack")
    if len(packages) != 1 or packages[0].get("name") != entry:
        raise PackageError(f"ReaPack index must contain exactly one {entry} package.")
    if packages[0].get("type") != "script":
        raise PackageError("ReaPack bridge package must be a script package.")
    versions = packages[0].findall("version")
    if len(versions) != 1 or versions[0].get("name") != version:
        raise PackageError(f"ReaPack index must contain exactly version {version!r}.")
    sources = {}
    main = []
    for source in versions[0].findall("source"):
        name = source.get("file") or entry
        if name in sources:
            raise PackageError(f"ReaPack index contains duplicate source {name!r}.")
        sources[name] = (source.text or "").strip()
        if source.get("main") == "main":
            main.append(name)
        elif "main" in source.attrib:
            raise PackageError(f"Unexpected ReaPack action section for {name!r}.")
    expected = {entry, *modules}
    if sources.keys() != expected:
        missing = sorted(expected - sources.keys())
        extra = sorted(sources.keys() - expected)
        raise PackageError(f"ReaPack index source list is incomplete (missing={missing}, extra={extra}).")
    if main != [entry]:
        raise PackageError(f"ReaPack index must register exactly one Main action ({entry}), got {main}.")
    return {
        "category": category, "package": entry, "version": version,
        "files": sorted(sources), "main": main, "main_actions": main,
        "support_files": sorted(sources.keys() - set(main)), "library_actions": [],
    }, sources


def _write_index_report(path, report):
    data = json.dumps(report, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    path.write_bytes(data)


def resolve_reapack_url_template(template, *, commit, version, public=False):
    """Resolve build identity placeholders before passing the template to reapack-index."""
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not VERSION_RE.fullmatch(version):
        raise PackageError("ReaPack URL verification requires a valid source commit and package version.")
    if not template:
        if public:
            raise PackageError("Public packaging requires an immutable hosted --url-template.")
        return None
    tokens = set(INDEX_URL_TOKEN_RE.findall(template))
    if "$commit" in tokens:
        raise PackageError(
            "URL templates must not use $commit: reapack-index expands it to the temporary "
            "staging commit. Use {source_commit} for the validated source commit.")
    resolved = template.replace("{source_commit}", commit).replace("{version}", version)
    if "{" in resolved or "}" in resolved or tokens - {"$path", "$version", "$package"}:
        raise PackageError("ReaPack URL template contains an unsupported placeholder.")
    if "$path" not in tokens:
        raise PackageError("ReaPack URL template must contain $path.")
    parsed = _split_reapack_url(resolved)
    if "$path" not in INDEX_URL_TOKEN_RE.findall(parsed.path + "?" + parsed.query):
        raise PackageError("ReaPack URL template must contain $path in the path or query.")
    if public:
        _validate_public_url(resolved)
    return resolved


def _split_reapack_url(url):
    if not url or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        raise PackageError(f"Invalid ReaPack source URL: {url!r}")
    try:
        parsed = urllib.parse.urlsplit(url)
        parsed.port  # Detect an invalid explicit port.
    except ValueError as error:
        raise PackageError(f"Invalid ReaPack source URL: {url!r}") from error
    if parsed.username is not None or parsed.password is not None or "#" in url:
        raise PackageError("ReaPack source URLs must not contain credentials or fragments.")
    return parsed


def _validate_public_url(url):
    parsed = _split_reapack_url(url)
    if parsed.scheme != "https":
        raise PackageError("Public packaging requires https:// source URLs; local/file URLs are refused.")
    host = (parsed.hostname or "").rstrip(".")
    if not host:
        raise PackageError("Public packaging source URL has no host.")
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local", ".internal")):
        raise PackageError("Public packaging refuses local URL hosts.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
                raise PackageError("Public packaging requires a public URL host.") from None
            return
    if not address.is_global or address.is_reserved or address.is_multicast:
        raise PackageError("Public packaging refuses private or non-routable URL hosts.")


def _index_url_key(url):
    """Compare the URL mapping after ordinary indexer URL normalization."""
    parsed = _split_reapack_url(url)

    def normalize_escapes(text, literal_chars):
        def substitute(escape):
            char = chr(int(escape[0][1:], 16))
            return char if char in literal_chars else escape[0].upper()

        return URL_ESCAPE_RE.sub(substitute, text)

    # Encoded slashes in path components and encoded query separators must
    # remain distinct from literal delimiters.
    path = normalize_escapes(parsed.path, URL_SEGMENT_CHARS)
    if not path and parsed.scheme in {"http", "https"}:
        path = "/"
    query_literal = (set(URL_SEGMENT_CHARS) | {"/", "?"}) - {"&", "+", ";"}
    pairs = []
    for pair in parsed.query.split("&"):
        key, equals, value = pair.partition("=")
        pairs.append(normalize_escapes(key, query_literal - {"="}) + equals
                     + normalize_escapes(value, query_literal))
    port = parsed.port
    if port is None:
        port = {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme, parsed.hostname, port, path, "&".join(pairs)


class _PublicSourceRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_url(url, timeout=60):
    _validate_public_url(url)
    request = urllib.request.Request(
        url, headers={"User-Agent": "mcp-reaper-package-bridge/1"})
    try:
        opener = urllib.request.build_opener(_PublicSourceRedirect())
        with opener.open(request, timeout=timeout) as response:
            _validate_public_url(response.geturl())
            data = response.read(MAX_REAPACK_SOURCE_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        raise PackageError(f"Could not verify hosted source {url}: {error}") from error
    if len(data) > MAX_REAPACK_SOURCE_BYTES:
        raise PackageError(f"Hosted source is unexpectedly large: {url}")
    return data


def _verify_reapack_sources(index_path, payload, *, template, version, category, public):
    _, sources = _validate_index(index_path, entry=ENTRY, modules=payload.keys() - {ENTRY},
                                 version=version, category_name=category)
    for name, url in sources.items():
        substitutions = {"$path": f"{category}/{name}", "$version": version,
                         "$package": f"{category}/{ENTRY}"}
        expected = INDEX_URL_TOKEN_RE.sub(lambda token: substitutions[token[0]], template)
        if public:
            _validate_public_url(url)
        if _index_url_key(url) != _index_url_key(expected):
            raise PackageError(f"ReaPack source URL for {name!r} does not match the configured template: {url!r}")
    if public:
        for name, url in sources.items():
            data = _fetch_url(url)
            if len(data) != len(payload[name]) or sha256_bytes(data) != sha256_bytes(payload[name]):
                raise PackageError(f"Hosted source does not match the exact generated bytes: {name}")
    return len(sources)


def verify_reapack_publication(*, tree=None, archive=None, url_template=None, commit, version,
                              bridge_dir=ROOT / "bridge", category=CATEGORY, public=False):
    """Verify a staged index or downloaded filtered archive using the producer's URL/byte checks."""
    if (tree is None) == (archive is None):
        raise PackageError("Specify exactly one ReaPack tree or archive to verify.")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", category):
        raise PackageError("Package category must contain only letters, digits, '_' or '-'.")
    template = resolve_reapack_url_template(url_template, commit=commit, version=version,
                                            public=public)
    names = [source.name for source in discover_bridge_files(bridge_dir)]
    if tree is not None:
        repo = Path(tree)
        directory = repo / category
        index = repo / "index.xml"
        if repo.is_symlink() or directory.is_symlink() or index.is_symlink():
            raise PackageError("ReaPack staging tree must not use symbolic links for the index or category.")
        payload = {}
        for name in names:
            path = directory / name
            if path.is_symlink() or not path.is_file():
                raise PackageError(f"ReaPack staged source is missing or not a regular file: {name}")
            payload[name] = path.read_bytes()
        template = template or f"{repo.resolve().as_uri()}/$path"
    else:
        if not template:
            raise PackageError("ReaPack archive verification requires its original URL template.")
        expected_files = {"index.xml", *(f"{category}/{name}" for name in names)}
        files = {}
        seen = set()
        try:
            with tarfile.open(archive, "r:gz") as handle:
                for member in handle:
                    name = member.name
                    if name in seen:
                        raise PackageError(f"Duplicate ReaPack archive member: {name}")
                    seen.add(name)
                    if name == category and member.isdir():
                        continue
                    if name not in expected_files or not member.isfile():
                        raise PackageError(f"Unexpected ReaPack archive member: {name}")
                    if not 0 <= member.size <= MAX_REAPACK_SOURCE_BYTES:
                        raise PackageError(f"ReaPack archive member has an invalid size: {name}")
                    with handle.extractfile(member) as content:
                        files[name] = content.read()
        except (OSError, EOFError, tarfile.TarError) as error:
            raise PackageError(f"Could not read the ReaPack publication archive: {error}") from error
        if files.keys() != expected_files:
            raise PackageError(f"ReaPack archive is missing files: {sorted(expected_files - files.keys())}")
        index = io.BytesIO(files["index.xml"])
        payload = {name: files[f"{category}/{name}"] for name in names}
    count = _verify_reapack_sources(index, payload, template=template, version=version,
                                    category=category, public=public)
    return {"state": "verified", "files": count, "url_template": template,
            "hosted_bytes": "verified" if public else "not_requested"}


def _run_indexer(indexer, repo, output_xml, *, version, entry, modules, category_name=CATEGORY,
                 url_template=None):
    if not indexer:
        return {"state": "blocked", "reason": "reapack-index is not installed (pinned prerequisite: 1.2.6)."}
    try:
        launcher = _indexer_command(indexer)
    except PackageError as error:
        return {"state": "blocked", "reason": str(error)}
    found_version, version_output = _read_index_version(launcher)
    if found_version != PINNED_INDEXER_VERSION:
        return {
            "state": "blocked",
            "reason": f"reapack-index {PINNED_INDEXER_VERSION} is required; found {found_version or 'unknown'}.",
            "observed": version_output,
        }
    _git_staging_repo(repo)
    url_template = url_template or f"{repo.resolve().as_uri()}/$path"
    ignored = [f"{category_name}/{module}" for module in modules]
    command = [
        *launcher, "--rebuild", "--no-commit", "--no-progress", "--quiet",
        "--no-warnings", "--name", PACKAGE_NAME, "--output", output_xml.name,
        "--url-template", url_template,
    ]
    for path in ignored:
        command.extend(["--ignore", path])
    command.append(str(repo))
    display_command = [
        Path(indexer).name, "--rebuild", "--no-commit", "--no-progress", "--quiet",
        "--no-warnings", "--name", PACKAGE_NAME, "--output", output_xml.name,
        "--url-template", "<url-template>",
    ]
    for path in ignored:
        display_command.extend(["--ignore", path])
    display_command.append("<generated-repository>")
    result = _run(command, cwd=repo)
    if result.returncode != 0:
        return {
            "state": "failed",
            "reason": "reapack-index did not generate the package index.",
            "command": display_command,
            "stdout": result.stdout[-4096:],
            "stderr": result.stderr[-4096:],
        }
    try:
        verified, _ = _validate_index(output_xml, entry=entry, modules=modules, version=version,
                                      category_name=category_name)
    except PackageError as error:
        return {
            "state": "failed",
            "reason": str(error),
            "command": display_command,
            "stdout": result.stdout[-4096:],
            "stderr": result.stderr[-4096:],
        }
    return {
        "state": "verified",
        "indexer_version": PINNED_INDEXER_VERSION,
        "package_version": version,
        "command": display_command,
        **{key: value for key, value in verified.items() if key != "version"},
    }


def _remove_generated_tree(path):
    """Remove a generated tree even when Git marked objects read-only on Windows."""
    def retry(function, target, _error):
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError as error:
            raise PackageError(f"Could not remove generated path {target}: {error}") from error

    shutil.rmtree(path, onerror=retry)


def _compose_source_tree(output, *, bridge_files, version, author, bridge_dir=ROOT / "bridge",
                         category_name=CATEGORY):
    generated = output / f"reapack-{version}"
    if generated.exists():
        marker = generated / ".mcp-reaper-generated"
        if not marker.is_file():
            raise PackageError(f"Refusing to replace an unowned directory: {generated}")
        _remove_generated_tree(generated)
    generated.mkdir(parents=True)
    (generated / ".mcp-reaper-generated").write_text("generated by scripts/package-bridge.py\n", encoding="utf-8")
    category = generated / category_name
    category.mkdir()
    modules = []
    for source in bridge_files:
        name = source.name
        if name == ENTRY:
            continue
        target = category / name
        # Keep the repository bytes exactly.  Standalone discovery is prevented
        # by passing an explicit reapack-index --ignore for each support module.
        target.write_bytes(source.read_bytes())
        modules.append(name)
    entry_data = (Path(bridge_dir) / ENTRY).read_bytes()
    entry_target = category / ENTRY
    entry_target.write_bytes(_metadata_header(version, author, modules) + entry_data)
    _validate_generated_entry(entry_target, entry=ENTRY, modules=modules, version=version)
    return generated, modules


def _prepare_publication_tree(repo, output, version, index_path):
    """Copy only index-listed files to a clean publication tree."""
    if not index_path.is_file():
        return None
    public = output / f"reapack-public-{version}"
    if public.exists():
        if not (public / "index.xml").is_file():
            raise PackageError(f"Refusing to replace an unowned publication tree: {public}")
        _remove_generated_tree(public)
    public.mkdir()
    shutil.copyfile(index_path, public / "index.xml")
    tree = ElementTree.parse(index_path)
    copied = 0
    for category in tree.getroot().findall("category"):
        category_name = category.get("name")
        if not category_name or ".." in Path(category_name).parts:
            raise PackageError("Index contains an unsafe category path.")
        for package in category.findall("reapack"):
            package_name = package.get("name")
            for version_node in package.findall("version"):
                for source in version_node.findall("source"):
                    name = source.get("file") or package_name
                    if not name or ".." in PurePosixPath(name).parts:
                        raise PackageError("Index contains an unsafe source path.")
                    source_path = repo / category_name / name
                    if not source_path.is_file():
                        raise PackageError(f"Index source is missing from the staging tree: {name}")
                    destination = public / category_name / name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source_path, destination)
                    copied += 1
    if copied == 0:
        raise PackageError("Publication tree contains no index-listed files.")
    if any(path.name in {".git", ".mcp-reaper-generated"} for path in public.rglob("*")):
        raise PackageError("Publication tree contains staging internals.")
    return public


def _archive_reapack(repo, archive_path):
    with tarfile.open(archive_path, "w:gz") as archive:
        for item in sorted(repo.rglob("*")):
            if item.name in {".git", ".mcp-reaper-generated"} or ".git" in item.parts:
                continue
            archive.add(item, arcname=item.relative_to(repo).as_posix(), recursive=False)
    return archive_path


def _compose_reaperpkg(output, *, bridge_files, version, author, target,
                       category_name=CATEGORY):
    package = output / f"mcp-reaper-{target}.ReaperPkg"
    if package.exists():
        package.unlink()
    prefix = f"Scripts/{category_name}"
    info = [
        f'NAME "{PACKAGE_NAME} bridge"',
        f'VERSION "{version}"',
        f'AUTHOR "{author}"',
        'URL "https://github.com/n0emo/mcp-reaper"',
    ]
    for source in bridge_files:
        if source.name != ENTRY:
            info.append(f"SCRIPT_NO_REG {prefix}/{source.name}")
    with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("reaper-package-info.txt", "\n".join(info) + "\n")
        for source in bridge_files:
            data = source.read_bytes()
            if source.name == ENTRY:
                data = _metadata_header(version, author, [item.name for item in bridge_files if item.name != ENTRY]) + data
            archive.writestr(f"{prefix}/{source.name}", data)
    return package


def target_platform(target):
    return {
        "x86_64-unknown-linux-gnu": ("linux", "x86_64"),
        "aarch64-unknown-linux-gnu": ("linux", "arm64"),
        "x86_64-pc-windows-msvc": ("windows", "x86_64"),
        "aarch64-pc-windows-msvc": ("windows", "arm64"),
        "aarch64-apple-darwin": ("macos", "arm64"),
        "x86_64-apple-darwin": ("macos", "x86_64"),
    }.get(target)


def extract_bridge_manifest_digest(data):
    digest = None
    position = 0
    while True:
        found = data.find(BRIDGE_MANIFEST_MARKER, position)
        if found < 0:
            break
        start = found + len(BRIDGE_MANIFEST_MARKER)
        end = data.find(b"\n", start, start + 65)
        if end == start + 64:
            try:
                candidate = data[start:end].decode("ascii")
            except UnicodeDecodeError:
                candidate = ""
            if SHA256_RE.fullmatch(candidate):
                if digest is not None:
                    raise PackageError("Executable contains duplicate/conflicting bridge manifest digests.")
                digest = candidate
        position = found + 1
    if digest is None:
        raise PackageError("Executable has no embedded MCP_REAPER_BRIDGE_MANIFEST_V1 digest.")
    return digest


def bridge_manifest_digest(version, bridge_files):
    rows = []
    for path in bridge_files:
        path = Path(path)
        kind = "bridge_entry" if path.name == ENTRY else "bridge_module"
        rows.append({
            "destination": f"{DESTINATION_PREFIX}/{path.name}",
            "kind": kind,
            "sha256": sha256_file(path),
        })
    rows.sort(key=lambda row: row["destination"])
    return sha256_bytes(canonical_json({
        "schema_version": 1,
        "name": PACKAGE_NAME,
        "version": version,
        "files": rows,
    }))


def _checked_universal_targets(targets):
    selected = tuple(targets)
    if not selected:
        raise PackageError("Universal ReaperPkg requires at least one target.")
    if len(set(selected)) != len(selected):
        raise PackageError("Universal ReaperPkg targets must not contain duplicates.")
    unknown = [target for target in selected if target not in REAPERPKG_PLATFORMS]
    if unknown:
        raise PackageError(f"Unsupported ReaperPkg targets: {unknown}")
    return selected


def _checked_archive_executable(packages_dir, target):
    spec = REAPERPKG_PLATFORMS[target]
    extension = "zip" if not spec["posix"] else "tar.gz"
    archive = Path(packages_dir) / f"mcp-reaper-{target}.{extension}"
    if not archive.is_file():
        raise PackageError(f"Missing server archive for {target}: {archive}")
    checksum_file = archive.with_name(archive.name + ".sha256")
    if not checksum_file.is_file():
        raise PackageError(f"Missing checksum sidecar for {target}: {checksum_file}")
    expected_checksum = f"{sha256_file(archive)}  {archive.name}\n"
    if checksum_file.read_text(encoding="ascii") != expected_checksum:
        raise PackageError(f"Incorrect checksum sidecar for {archive.name}.")
    executable_name = spec["executable"]
    expected_member = f"mcp-reaper-{target}/{executable_name}"
    if extension == "zip":
        with zipfile.ZipFile(archive) as bundle:
            members = [entry for entry in bundle.infolist() if entry.filename == expected_member]
            if len(members) != 1 or stat.S_ISLNK(members[0].external_attr >> 16):
                raise PackageError(f"{archive.name}: expected one regular {expected_member}.")
            return bundle.read(members[0])
    with tarfile.open(archive, "r:gz") as bundle:
        members = [entry for entry in bundle if entry.name == expected_member]
        if len(members) != 1 or not members[0].isfile() or not (members[0].mode & 0o111):
            raise PackageError(f"{archive.name}: expected one executable {expected_member}.")
        with bundle.extractfile(members[0]) as handle:
            return handle.read()


def _checked_bootstrap_extension(packages_dir, target):
    spec = REAPERPKG_PLATFORMS[target]
    ext_target = spec["extension_target"]
    path = Path(packages_dir) / f"mcp-reaper-{ext_target}.{spec['extension_artifact']}"
    if path.is_symlink() or not path.is_file():
        raise PackageError(f"Missing bootstrap extension for {target}: {path}")
    data = path.read_bytes()
    if binary_architecture_from_bytes(data) != target_platform(ext_target):
        raise PackageError(f"Bootstrap extension {path.name} architecture does not match {ext_target}.")
    if b"ReaperPluginEntry" not in data:
        raise PackageError(f"Bootstrap extension {path.name} does not export ReaperPluginEntry.")
    return data


def _zip_entry_write(archive, arcname, data, *, mode=0o644):
    info = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | mode) << 16
    archive.writestr(info, data)


def build_universal_reaperpkg(*, packages_dir, output_dir, bridge_dir=ROOT / "bridge",
                              version=None, author="Albert Shefner", targets=TARGETS,
                              source_commit_value=None, clean=False):
    packages_dir = Path(packages_dir)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    targets = _checked_universal_targets(targets)
    version = version or package_version()
    if not VERSION_RE.fullmatch(version):
        raise PackageError(f"Invalid ReaperPkg version: {version!r}")
    bridge_files = discover_bridge_files(bridge_dir)
    expected_bridge_digest = bridge_manifest_digest(version, bridge_files)

    entries = {}
    shared_source_sha = None
    for target in targets:
        spec = REAPERPKG_PLATFORMS[target]
        exe_bytes = _checked_archive_executable(packages_dir, target)
        if binary_architecture_from_bytes(exe_bytes) != target_platform(target):
            raise PackageError(f"{target}: executable architecture does not match target.")
        identity = extract_build_identity(
            exe_bytes, expected_version=version, expected_target=target)
        if source_commit_value is not None and identity["source"]["base_commit"] != source_commit_value:
            raise PackageError(f"{target}: embedded source commit does not match {source_commit_value}.")
        if clean and identity["source"]["dirty"] is not False:
            raise PackageError(f"{target}: release ReaperPkg cannot include a dirty-tree binary.")
        if shared_source_sha is None:
            shared_source_sha = identity["source"]["sha256"]
        elif identity["source"]["sha256"] != shared_source_sha:
            raise PackageError(
                f"{target}: binary source digest {identity['source']['sha256']} differs from {shared_source_sha}.")
        exe_bridge_digest = extract_bridge_manifest_digest(exe_bytes)
        if exe_bridge_digest != expected_bridge_digest:
            raise PackageError(
                f"{target}: binary bridge manifest {exe_bridge_digest} does not match bridge/ ({expected_bridge_digest}).")
        ext_bytes = _checked_bootstrap_extension(packages_dir, target)

        manifest = {
            "schema_version": 1,
            "kind": WORKER_MANIFEST_KIND,
            "worker_protocol": WORKER_PROTOCOL,
            "bridge_version": version,
            "target": target,
            "path": f"bin/{spec['executable']}",
            "bytes": len(exe_bytes),
            "sha256": sha256_bytes(exe_bytes),
            "bridge_manifest_sha256": expected_bridge_digest,
            "build": {
                "version": version,
                "source_commit": identity["source"]["base_commit"],
                "target": target,
                "source": identity["source"],
            },
            "owner": {"kind": "reaper-package", "name": PACKAGE_NAME},
        }
        prefix = spec["prefix"]
        entries[f"{prefix}/{DESTINATION_PREFIX}/bin/{spec['package_executable']}"] = (
            exe_bytes, 0o755 if spec["posix"] else 0o644)
        entries[f"{prefix}/{DESTINATION_PREFIX}/{WORKER_MANIFEST_NAME}"] = (
            json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n", 0o644)
        entries[f"{prefix}/UserPlugins/{spec['extension_name']}"] = (
            ext_bytes, 0o755 if spec["posix"] else 0o644)

    info_lines = [
        f'NAME "{PACKAGE_NAME}"',
        f'VERSION "{version}"',
        f'AUTHOR "{author}"',
        'URL "https://github.com/n0emo/mcp-reaper"',
    ]
    for source in bridge_files:
        if source.name != ENTRY:
            info_lines.append(f"SCRIPT_NO_REG {DESTINATION_PREFIX}/{source.name}")
    entries["reaper-package-info.txt"] = (("\n".join(info_lines) + "\n").encode("utf-8"), 0o644)
    for source in bridge_files:
        entries[f"{DESTINATION_PREFIX}/{source.name}"] = (source.read_bytes(), 0o644)

    package = output_dir / f"mcp-reaper-v{version}.ReaperPkg"
    staging = output_dir / f".{package.name}.tmp"
    with zipfile.ZipFile(staging, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname in sorted(entries):
            data, mode = entries[arcname]
            _zip_entry_write(archive, arcname, data, mode=mode)
    os.replace(staging, package)
    package.with_name(package.name + ".sha256").write_text(
        f"{sha256_file(package)}  {package.name}\n", encoding="ascii")
    return verify_universal_reaperpkg(
        package, version=version, expected_targets=targets,
        bridge_dir=bridge_dir, clean=clean)


def _parse_package_info(text):
    metadata = {}
    no_reg = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r'^([A-Z_]+)\s+"(.*)"$', line)
        if match:
            key, value = match.group(1), match.group(2)
            if key in metadata:
                raise PackageError(f"Duplicate {key} directive in reaper-package-info.txt.")
            metadata[key] = value
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise PackageError(f"Malformed directive in reaper-package-info.txt: {line!r}")
        key, value = parts[0], parts[1].strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        if key == "SCRIPT_NO_REG":
            no_reg.append(value)
        elif key == "OS_NO_WARN":
            raise PackageError("Universal ReaperPkg must not set OS_NO_WARN.")
        else:
            raise PackageError(f"Unexpected directive in reaper-package-info.txt: {key!r}")
    return metadata, no_reg


def verify_universal_reaperpkg(package_path, *, version=None, expected_targets=TARGETS,
                               bridge_dir=None, clean=False):
    package_path = Path(package_path)
    if not package_path.is_file():
        raise PackageError(f"ReaperPkg does not exist: {package_path}")
    expected_targets = _checked_universal_targets(expected_targets)
    prefix_to_target = {REAPERPKG_PLATFORMS[t]["prefix"]: t for t in expected_targets}
    all_valid_prefixes = {spec["prefix"] for spec in REAPERPKG_PLATFORMS.values()}

    with zipfile.ZipFile(package_path) as archive:
        seen = set()
        raw_entries = {}
        for info in archive.infolist():
            name = info.filename
            if name in seen:
                raise PackageError(f"{package_path.name}: duplicate ZIP entry {name!r}.")
            seen.add(name)
            if info.is_dir():
                raise PackageError(f"{package_path.name}: unexpected directory entry {name!r}.")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise PackageError(f"{package_path.name}: symlink entry {name!r} is forbidden.")
            if not name or name.startswith("/") or "\\" in name or "//" in name:
                raise PackageError(f"{package_path.name}: unsafe ZIP path {name!r}.")
            if name.lower().endswith(".exe"):
                raise PackageError(f"{package_path.name}: REAPER rejects .exe entries in ReaperPkg: {name!r}.")
            parts = name.split("/")
            if any(part in {"", ".", ".."} for part in parts):
                raise PackageError(f"{package_path.name}: traversal or empty segment in {name!r}.")
            raw_entries[name] = archive.read(info)

    if "reaper-package-info.txt" not in raw_entries:
        raise PackageError(f"{package_path.name}: missing reaper-package-info.txt.")
    metadata, no_reg = _parse_package_info(raw_entries["reaper-package-info.txt"].decode("utf-8"))
    if metadata.get("NAME") != PACKAGE_NAME:
        raise PackageError(f"{package_path.name}: NAME must be {PACKAGE_NAME!r}.")
    pkg_version = metadata.get("VERSION", "")
    if not VERSION_RE.fullmatch(pkg_version) or (version is not None and pkg_version != version):
        raise PackageError(f"{package_path.name}: VERSION mismatch ({pkg_version!r} vs {version!r}).")
    for required_key in ("AUTHOR", "URL"):
        if not metadata.get(required_key):
            raise PackageError(f"{package_path.name}: missing {required_key} in reaper-package-info.txt.")

    shared_entries = {}
    platform_entries = {target: {} for target in expected_targets}
    for name, data in raw_entries.items():
        if name == "reaper-package-info.txt":
            continue
        top, _, rest = name.partition("/")
        if top.startswith("os_"):
            if top not in all_valid_prefixes:
                raise PackageError(f"{package_path.name}: unsupported or overlapping prefix {top!r}.")
            if top not in prefix_to_target:
                continue
            dest_top = rest.partition("/")[0]
            if dest_top not in REAPERPKG_SUPPORTED_DIRS or not rest:
                raise PackageError(f"{package_path.name}: unsupported destination {rest!r} under {top}.")
            platform_entries[prefix_to_target[top]][rest] = data
        else:
            if top not in REAPERPKG_SUPPORTED_DIRS:
                raise PackageError(f"{package_path.name}: unsupported root entry {name!r}.")
            shared_entries[name] = data

    shared_lua = {
        name: data for name, data in shared_entries.items()
        if name.startswith(f"{DESTINATION_PREFIX}/") and name.endswith(".lua")
    }
    if set(shared_entries) != set(shared_lua):
        raise PackageError(f"{package_path.name}: unexpected shared non-Lua entries.")
    entry_dest = f"{DESTINATION_PREFIX}/{ENTRY}"
    show_path_dest = f"{DESTINATION_PREFIX}/mcp_reaper_show_executable_path.lua"
    if entry_dest not in shared_lua or show_path_dest not in shared_lua:
        raise PackageError(f"{package_path.name}: missing required bridge or show-path Lua script.")
    expected_no_reg = sorted(dest for dest in shared_lua if dest != entry_dest)
    if sorted(no_reg) != expected_no_reg or len(no_reg) != len(set(no_reg)):
        raise PackageError(f"{package_path.name}: SCRIPT_NO_REG does not match support Lua modules.")

    if bridge_dir is not None:
        disk_files = discover_bridge_files(bridge_dir)
        expected_shared = {f"{DESTINATION_PREFIX}/{path.name}": path.read_bytes() for path in disk_files}
        if shared_lua != expected_shared:
            raise PackageError(f"{package_path.name}: shared Lua scripts do not match {bridge_dir}.")

    lua_rows = []
    for dest, data in sorted(shared_lua.items()):
        if not NAME_RE.fullmatch(PurePosixPath(dest).name):
            raise PackageError(f"{package_path.name}: invalid Lua module name {dest!r}.")
        lua_rows.append({
            "destination": dest,
            "kind": "bridge_entry" if dest == entry_dest else "bridge_module",
            "sha256": sha256_bytes(data),
        })
    bridge_digest = sha256_bytes(canonical_json({
        "schema_version": 1,
        "name": PACKAGE_NAME,
        "version": pkg_version,
        "files": lua_rows,
    }))

    shared_source_sha = None
    inventories = {}
    for target in expected_targets:
        spec = REAPERPKG_PLATFORMS[target]
        plat = platform_entries[target]
        overlap = set(shared_entries) & set(plat)
        if overlap:
            raise PackageError(f"{package_path.name}: {target} overlaps shared destinations: {sorted(overlap)}")
        exe_dest = f"{DESTINATION_PREFIX}/bin/{spec['package_executable']}"
        manifest_dest = f"{DESTINATION_PREFIX}/{WORKER_MANIFEST_NAME}"
        ext_dest = f"UserPlugins/{spec['extension_name']}"
        expected_plat = {exe_dest, manifest_dest, ext_dest}
        if set(plat) != expected_plat:
            raise PackageError(
                f"{package_path.name}: {target} payload {sorted(plat)} != expected {sorted(expected_plat)}")

        exe_bytes = plat[exe_dest]
        if binary_architecture_from_bytes(exe_bytes) != target_platform(target):
            raise PackageError(f"{package_path.name}: {target} executable architecture mismatch.")
        identity = extract_build_identity(exe_bytes, expected_version=pkg_version, expected_target=target)
        if clean and identity["source"]["dirty"] is not False:
            raise PackageError(f"{package_path.name}: {target} binary reports a dirty tree.")
        if shared_source_sha is None:
            shared_source_sha = identity["source"]["sha256"]
        elif identity["source"]["sha256"] != shared_source_sha:
            raise PackageError(f"{package_path.name}: {target} source digest mismatch across targets.")
        if extract_bridge_manifest_digest(exe_bytes) != bridge_digest:
            raise PackageError(f"{package_path.name}: {target} binary bridge manifest digest mismatch.")

        manifest = json.loads(plat[manifest_dest].decode("utf-8"))
        expected_manifest = {
            "schema_version": 1,
            "kind": WORKER_MANIFEST_KIND,
            "worker_protocol": WORKER_PROTOCOL,
            "bridge_version": pkg_version,
            "target": target,
            "path": f"bin/{spec['executable']}",
            "bytes": len(exe_bytes),
            "sha256": sha256_bytes(exe_bytes),
            "bridge_manifest_sha256": bridge_digest,
            "build": {
                "version": pkg_version,
                "source_commit": identity["source"]["base_commit"],
                "target": target,
                "source": identity["source"],
            },
            "owner": {"kind": "reaper-package", "name": PACKAGE_NAME},
        }
        if manifest != expected_manifest:
            raise PackageError(f"{package_path.name}: {target} artifact-worker.json does not match payload.")

        ext_bytes = plat[ext_dest]
        ext_target = spec["extension_target"]
        if binary_architecture_from_bytes(ext_bytes) != target_platform(ext_target):
            raise PackageError(f"{package_path.name}: {target} bootstrap extension architecture mismatch.")
        if b"ReaperPluginEntry" not in ext_bytes:
            raise PackageError(f"{package_path.name}: {target} bootstrap extension missing ReaperPluginEntry.")

        inventories[target] = sorted([*shared_entries.keys(), *plat.keys()])

    return {
        "schema_version": 1,
        "kind": "mcp-reaper-universal-reaperpkg",
        "package": package_path.name,
        "sha256": sha256_file(package_path),
        "version": pkg_version,
        "targets": list(expected_targets),
        "bridge_manifest_sha256": bridge_digest,
        "source_sha256": shared_source_sha,
        "destinations_per_target": inventories,
    }


def extract_build_identity(data, *, expected_version=None, expected_target=None):
    occurrences = data.count(BUILD_IDENTITY_MARKER)
    if occurrences == 0:
        raise PackageError(
            "Companion executable has no embedded MCP_REAPER_BUILD_IDENTITY_V1 identity.")
    if occurrences != 1:
        raise PackageError("Companion executable contains duplicate/conflicting build identity markers.")
    marker = data.find(BUILD_IDENTITY_MARKER)
    start = marker + len(BUILD_IDENTITY_MARKER)
    end = data.find(b"\n", start, start + BUILD_IDENTITY_MAX + 1)
    if end < 0 or end - start > BUILD_IDENTITY_MAX:
        raise PackageError("Embedded build identity is unterminated or exceeds 16 KiB.")
    try:
        identity = json.loads(data[start:end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PackageError(f"Embedded build identity is not valid UTF-8 JSON: {error}") from error
    if not isinstance(identity, dict) or identity.get("schema_version") != 1:
        raise PackageError("Embedded build identity has an unsupported schema.")
    version = identity.get("version")
    target = identity.get("target")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise PackageError("Embedded build identity version is invalid.")
    if target not in TARGETS:
        raise PackageError("Embedded build identity target is invalid.")
    source = identity.get("source")
    if not isinstance(source, dict):
        raise PackageError("Embedded build identity has no source object.")
    if source.get("kind") != BUILD_IDENTITY_KIND:
        raise PackageError(
            f"Embedded build identity source.kind must be {BUILD_IDENTITY_KIND!r}.")
    if not isinstance(source.get("sha256"), str) or not SHA256_RE.fullmatch(source["sha256"]):
        raise PackageError("Embedded build identity source.sha256 is invalid.")
    base_commit = source.get("base_commit")
    if base_commit is not None and (not isinstance(base_commit, str)
                                    or not re.fullmatch(r"[a-f0-9]{40}", base_commit)):
        raise PackageError("Embedded build identity source.base_commit must be 40 hex or null.")
    if not isinstance(source.get("dirty"), bool):
        raise PackageError("Embedded build identity source.dirty must be boolean.")
    if expected_version is not None and version != expected_version:
        raise PackageError("Embedded build identity version does not match the package.")
    if expected_target is not None and target != expected_target:
        raise PackageError("Embedded build identity target does not match the package.")
    return {
        "schema_version": 1,
        "version": version,
        "target": target,
        "source": {
            "kind": BUILD_IDENTITY_KIND,
            "sha256": source["sha256"],
            "base_commit": base_commit,
            "dirty": source["dirty"],
        },
    }


def binary_architecture(path):
    """Identify an executable's OS family/architecture from its header only."""
    data = Path(path).read_bytes()[:4096]
    if data.startswith(b"\xcf\xfa\xed\xfe") and len(data) >= 8:
        cpu = int.from_bytes(data[4:8], "little")
        return ("macos", "arm64") if cpu == 0x0100000C else \
               ("macos", "x86_64") if cpu == 0x01000007 else (None, None)
    if data.startswith(b"\x7fELF") and len(data) >= 20:
        machine = int.from_bytes(data[18:20], "little")
        return ("linux", "arm64") if machine == 0xB7 else \
               ("linux", "x86_64") if machine == 0x3E else (None, None)
    if data.startswith(b"MZ") and len(data) >= 64:
        offset = int.from_bytes(data[0x3C:0x40], "little")
        header = data[offset:offset + 6] if offset + 6 <= len(data) else b""
        if header.startswith(b"PE\0\0") and len(data) >= offset + 6:
            machine = int.from_bytes(data[offset + 4:offset + 6], "little")
            return ("windows", "arm64") if machine == 0xAA64 else \
                   ("windows", "x86_64") if machine == 0x8664 else (None, None)
    return (None, None)


def write_worker_manifest(manifest_path, executable, *, target, version, source_commit_value=None,
                          expected_source_sha256=None, owner=None):
    manifest_path = Path(manifest_path)
    executable = Path(executable)
    if executable.is_symlink() or not executable.is_file():
        raise PackageError(f"Companion executable must be a regular file: {executable}")
    if target not in TARGETS:
        raise PackageError(f"Unknown companion target: {target!r}")
    if not VERSION_RE.fullmatch(version):
        raise PackageError(f"Invalid bridge version: {version!r}")
    if source_commit_value is not None and not re.fullmatch(r"[a-f0-9]{40}", source_commit_value):
        raise PackageError("Caller source commit must be 40 lowercase hex when supplied.")
    actual_platform = binary_architecture(executable)
    if actual_platform != target_platform(target):
        raise PackageError(
            f"Companion executable architecture {actual_platform} does not match {target}.")
    data = executable.read_bytes()
    identity = extract_build_identity(data, expected_version=version, expected_target=target)
    if source_commit_value is not None \
            and identity["source"]["base_commit"] != source_commit_value:
        raise PackageError(
            "Caller source commit does not match the embedded build identity base commit.")
    if expected_source_sha256 is not None \
            and identity["source"]["sha256"] != expected_source_sha256:
        raise PackageError(
            "Caller expected source identity does not match the embedded build identity.")
    try:
        relative = executable.resolve().relative_to(manifest_path.resolve().parent)
    except ValueError as error:
        raise PackageError("Companion executable must be inside the manifest directory tree.") from error
    relative_text = relative.as_posix()
    if relative_text.startswith("../") or relative_text.startswith("/") or ".." in relative.parts:
        raise PackageError("Companion manifest path must stay relative to the manifest.")
    if relative.name not in WORKER_EXECUTABLE_NAMES:
        raise PackageError("Companion executable must use a supported worker filename.")
    manifest = {
        "schema_version": 1,
        "kind": WORKER_MANIFEST_KIND,
        "worker_protocol": WORKER_PROTOCOL,
        "bridge_version": version,
        "target": target,
        "path": relative_text,
        "bytes": len(data),
        "sha256": sha256_bytes(data),
        "build": {
            "version": version,
            "source_commit": identity["source"]["base_commit"],
            "target": target,
            "source": identity["source"],
        },
        "owner": owner or {"kind": "package-archive", "name": PACKAGE_NAME},
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes(json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n")
    return manifest


def _read_archive_members(path, suffix, executable_name):
    member_names = []
    executable = None
    manifest = None
    manifest_member = None
    try:
        if suffix.endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                member_names = archive.namelist()
                for name in member_names:
                    if Path(name).name == executable_name and executable is None:
                        executable = archive.read(name)
                    if Path(name).name == WORKER_MANIFEST_NAME and manifest is None:
                        manifest_member = name
                        manifest = archive.read(name)
        elif suffix.endswith((".tar.gz", ".tgz")):
            with tarfile.open(path, "r:gz") as archive:
                member_names = archive.getnames()
                for member in archive.getmembers():
                    if not member.isfile():
                        continue
                    if Path(member.name).name == executable_name and executable is None:
                        handle = archive.extractfile(member)
                        if handle is not None:
                            executable = handle.read()
                    if Path(member.name).name == WORKER_MANIFEST_NAME and manifest is None:
                        handle = archive.extractfile(member)
                        if handle is not None:
                            manifest_member = member.name
                            manifest = handle.read()
        else:
            raise PackageError(f"Unsupported companion archive format: {path.name}")
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        raise PackageError(f"Companion archive cannot be read: {error}") from error
    return member_names, executable, manifest_member, manifest


def _verify_worker_manifest(manifest, executable, *, executable_member, manifest_member, target,
                            expected_version=None):
    if not isinstance(manifest, dict):
        raise PackageError("Artifact-worker manifest is not a JSON object.")
    if manifest.get("schema_version") != 1 or manifest.get("kind") != WORKER_MANIFEST_KIND:
        raise PackageError("Artifact-worker manifest has an unsupported schema/kind.")
    if manifest.get("worker_protocol") != WORKER_PROTOCOL:
        raise PackageError("Artifact-worker manifest protocol is not v1.")
    if manifest.get("target") != target:
        raise PackageError("Artifact-worker manifest target does not match the archive target.")
    bridge_version = manifest.get("bridge_version")
    if not isinstance(bridge_version, str) or not VERSION_RE.fullmatch(bridge_version):
        raise PackageError("Artifact-worker manifest bridge_version is invalid.")
    if expected_version is not None and bridge_version != expected_version:
        raise PackageError("Artifact-worker manifest bridge_version does not match the package.")
    relative = manifest.get("path")
    if not isinstance(relative, str) or not relative:
        raise PackageError("Artifact-worker manifest path is missing.")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or "\\" in relative:
        raise PackageError("Artifact-worker manifest path is not safely relative.")
    if path.name not in WORKER_EXECUTABLE_NAMES:
        raise PackageError("Artifact-worker manifest does not name a supported worker executable.")
    expected_member = str(PurePosixPath(manifest_member).parent / path)
    if expected_member != executable_member:
        raise PackageError("Artifact-worker manifest path does not resolve to the packaged executable.")
    if not isinstance(manifest.get("sha256"), str) or not SHA256_RE.fullmatch(manifest["sha256"]):
        raise PackageError("Artifact-worker manifest digest is invalid.")
    if sha256_bytes(executable) != manifest["sha256"]:
        raise PackageError("Artifact-worker manifest digest does not match the packaged executable.")
    if manifest.get("bytes") != len(executable):
        raise PackageError("Artifact-worker manifest byte count does not match the packaged executable.")
    build = manifest.get("build")
    if not isinstance(build, dict) or build.get("version") != bridge_version:
        raise PackageError("Artifact-worker manifest build version does not match bridge_version.")
    base_commit = build.get("source_commit")
    if base_commit is not None and (not isinstance(base_commit, str)
                                    or not re.fullmatch(r"[a-f0-9]{40}", base_commit)):
        raise PackageError("Artifact-worker manifest build source_commit must be 40 hex or null.")
    if build.get("target", target) != target:
        raise PackageError("Artifact-worker manifest build target does not match the manifest target.")
    if binary_architecture_from_bytes(executable) != target_platform(target):
        raise PackageError("Artifact-worker executable architecture does not match its target.")
    if b"artifact-worker" not in executable:
        raise PackageError("Artifact-worker executable does not advertise the artifact-worker command.")
    embedded = extract_build_identity(
        executable, expected_version=bridge_version, expected_target=target)
    if build.get("source") != embedded["source"] \
            or build.get("source_commit") != embedded["source"]["base_commit"]:
        raise PackageError("Artifact-worker manifest source identity does not match the binary.")
    owner = manifest.get("owner")
    if not isinstance(owner, dict) or owner.get("kind") != "package-archive":
        raise PackageError("Archive artifact-worker manifest must use the package-archive owner.")
    return manifest


def binary_architecture_from_bytes(data):
    if data.startswith(b"\xcf\xfa\xed\xfe") and len(data) >= 8:
        cpu = int.from_bytes(data[4:8], "little")
        return ("macos", "arm64") if cpu == 0x0100000C else \
               ("macos", "x86_64") if cpu == 0x01000007 else (None, None)
    if data.startswith(b"\x7fELF") and len(data) >= 20:
        machine = int.from_bytes(data[18:20], "little")
        return ("linux", "arm64") if machine == 0xB7 else \
               ("linux", "x86_64") if machine == 0x3E else (None, None)
    if data.startswith(b"MZ") and len(data) >= 64:
        offset = int.from_bytes(data[0x3C:0x40], "little")
        header = data[offset:offset + 6] if offset + 6 <= len(data) else b""
        if header.startswith(b"PE\0\0") and len(data) >= offset + 6:
            machine = int.from_bytes(data[offset + 4:offset + 6], "little")
            return ("windows", "arm64") if machine == 0xAA64 else \
                   ("windows", "x86_64") if machine == 0x8664 else (None, None)
    return (None, None)


def _inspect_server_archive(archive_path, target, expected_version=None):
    path = Path(archive_path)
    if not path.is_file():
        raise PackageError(f"Companion server archive does not exist: {path}")
    suffix = path.name.lower()
    if target not in suffix:
        raise PackageError(f"Companion archive name {path.name!r} does not match target {target!r}.")
    executable_name = "mcp-reaper.exe" if "windows" in target else "mcp-reaper"
    member_names, executable, manifest_member, manifest_data = _read_archive_members(
        path, suffix, executable_name)
    executables = [name for name in member_names if Path(name).name == executable_name]
    if len(executables) != 1 or executable is None:
        raise PackageError(
            f"Companion archive must contain exactly one {executable_name}, found {executables}."
        )
    worker_supported = b"artifact-worker" in executable
    manifest_state = "absent"
    manifest_error = None
    verified_manifest = None
    if manifest_data is not None:
        try:
            manifest = json.loads(manifest_data.decode("utf-8"))
            verified_manifest = _verify_worker_manifest(
                manifest, executable, executable_member=executables[0],
                manifest_member=manifest_member, target=target,
                expected_version=expected_version)
        except (UnicodeDecodeError, json.JSONDecodeError, PackageError) as error:
            manifest_state = "invalid"
            manifest_error = str(error)
        else:
            manifest_state = "verified"
    if manifest_state == "invalid":
        return {
            "state": "blocked",
            "reason": f"Artifact-worker manifest did not verify: {manifest_error}",
            "archive": file_record(path),
            "target": target,
            "executable": executables[0],
            "manifest_state": manifest_state,
            "worker": {
                "protocol": WORKER_PROTOCOL,
                "state": "blocked",
                "protocol_state": "blocked",
                "identity_verified": False,
                "verified": False,
                "enabled": False,
                "reason": "Packaged artifact-worker manifest did not verify.",
            },
        }
    if manifest_state == "verified":
        state = "packaged"
        reason = ("Artifact-worker identity, digest, target and protocol metadata verified; "
                  "runtime jobs remain a native qualification prerequisite.")
    elif worker_supported:
        state = "advertised"
        reason = ("Companion executable advertises artifact-worker but carries no "
                  "artifact-worker.json; it is not eligible for verified installation.")
    else:
        state = "blocked"
        reason = "Companion executable does not expose artifact-worker."
    return {
        "state": "available" if state in {"packaged", "advertised"} else "blocked",
        "reason": "Companion archive is available.",
        "archive": file_record(path),
        "target": target,
        "executable": executables[0],
        "manifest_state": manifest_state,
        "worker": {
            "protocol": WORKER_PROTOCOL,
            "state": state,
            "protocol_state": "verified_manifest" if state == "packaged" else "advertised"
                               if state == "advertised" else "blocked",
            "identity_verified": state == "packaged",
            "verified": False,
            "enabled": False,
            "command": [executable_name, "artifact-worker", "--bridge-dir", "ABS", "--job-id", "ID"],
            "build": (verified_manifest.get("build") if verified_manifest else None),
            "source_identity": (verified_manifest.get("build", {}).get("source")
                                if verified_manifest else None),
            "reason": reason,
        },
    }


def build(*, output, bridge_dir=ROOT / "bridge", version=None, author="Albert Shefner",
          package_format="ReaPack", source_commit_value=None,
          server_archive=None, server_target=None, category=CATEGORY, indexer=None,
          url_template=None, public=False, strict=False):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    version = version or package_version()
    if not VERSION_RE.fullmatch(version):
        raise PackageError(f"Invalid package version: {version!r}")
    target = server_target or default_target()
    if target not in TARGETS:
        raise PackageError(f"Unknown server target: {target!r}")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", category):
        raise PackageError("Package category must contain only letters, digits, '_' or '-'.")
    commit = source_commit(supplied=source_commit_value)
    if public and package_format != "ReaPack":
        raise PackageError("Public packaging applies only to the ReaPack format.")
    resolved_template = resolve_reapack_url_template(
        url_template, commit=commit, version=version, public=public)
    sources = discover_bridge_files(bridge_dir)
    modules = [source.name for source in sources if source.name != ENTRY]

    report = {
        "schema_version": 1,
        "name": PACKAGE_NAME,
        "version": version,
        "format": package_format,
        "target": target,
        "source_commit": commit,
        "bridge_modules": sorted(modules),
        "bridge_module_count": len(modules),
        "indexer": None,
        "companion": None,
        "worker_verified": False,
        "worker_enabled": False,
        "native_import": {
            "state": "untested",
            "qualified": False,
            "reason": (f"Native {package_format} import, dependent-library installation and action "
                       "registration require separate observation on a disposable REAPER host."),
        },
        "cold_start": {"state": "untested"},
        "worker_execution": {"state": "untested"},
        "signing": {"state": "not_checked", "reason": "Archive signing is verified separately."},
        "public": ({"state": "pending", "url_template": resolved_template}
                   if public else {"state": "not_requested"}),
        "state": "available",
        "blocked": [],
    }

    companion_record = None
    if server_archive:
        companion_record = _inspect_server_archive(server_archive, target, version)
    else:
        candidate = output / f"mcp-reaper-{target}.tar.gz"
        if not candidate.is_file():
            candidate = output / f"mcp-reaper-{target}.zip"
        if candidate.is_file():
            server_archive = candidate
            companion_record = _inspect_server_archive(candidate, target, version)
        else:
            companion_record = {
                "state": "blocked",
                "reason": "Companion archive is not available; run scripts/package.sh or pass --server-archive.",
                "target": target,
                "worker": {"protocol": WORKER_PROTOCOL, "state": "blocked",
                           "reason": "Companion executable is not available."},
            }
    report["companion"] = companion_record
    if companion_record["state"] != "available":
        report["state"] = "blocked"
        report["blocked"].append("companion")

    payload = {}
    if package_format == "ReaPack":
        repo, generated_modules = _compose_source_tree(
            output, bridge_files=sources, version=version, author=author,
            bridge_dir=bridge_dir, category_name=category)
        indexer_path = indexer or os.environ.get("REAPACK_INDEX") or shutil.which("reapack-index")
        index_report = _run_indexer(indexer_path, repo, repo / "index.xml",
                                    version=version, entry=ENTRY, modules=generated_modules,
                                    category_name=category, url_template=resolved_template)
        report["indexer"] = index_report
        if index_report["state"] == "failed":
            report["state"] = "failed"
        elif index_report["state"] == "blocked":
            report["state"] = "blocked"
            report["blocked"].append("indexer")
        payload = {
            source.name: (repo / category / source.name).read_bytes()
            for source in sources
        }
        if public and index_report["state"] == "verified":
            try:
                verified_sources = _verify_reapack_sources(
                    repo / "index.xml", payload, template=resolved_template,
                    version=version, category=category, public=True)
            except PackageError as error:
                report["public"] = {"state": "failed", "url_template": resolved_template,
                                    "reason": str(error)}
                report["state"] = "failed"
                report["blocked"].append("public_hosted_bytes")
            else:
                report["public"] = {"state": "verified", "url_template": resolved_template,
                                     "files": verified_sources}
        public_tree = _prepare_publication_tree(
            repo, output, version, repo / "index.xml") if index_report["state"] == "verified" else None
        archive_source = public_tree or repo
        archive_path = _archive_reapack(
            archive_source, output / f"mcp-reaper-{target}.bridge-reapack.tar.gz")
        package_record = {
            "entry": ENTRY,
            "category": category,
            "repository": str((public_tree or repo).relative_to(output)),
            "staging_repository": str(repo.relative_to(output)),
            "archive": file_record(archive_path),
            "destinations": [f"Scripts/{category}/{source.name}" for source in sources],
        }
        report["publication_tree"] = (str(public_tree.relative_to(output))
                                      if public_tree is not None else None)
        report["staging_tree"] = str(repo.relative_to(output))
    elif package_format == "ReaperPkg":
        archive_path = _compose_reaperpkg(output, bridge_files=sources, version=version,
                                          author=author, target=target, category_name=category)
        report["indexer"] = {"state": "untested",
                             "reason": "ReaperPkg import requires a disposable native host."}
        report["state"] = "unqualified"
        report["blocked"].append("reaperpkg_native_import")
        package_record = {
            "entry": ENTRY,
            "archive": file_record(archive_path),
            "destinations": [f"Scripts/{category}/{source.name}" for source in sources],
        }
        for source in sources:
            data = source.read_bytes()
            if source.name == ENTRY:
                data = _metadata_header(version, author, modules) + data
            payload[source.name] = data
    else:
        raise PackageError(f"Unsupported package format: {package_format}")

    manifest_path = output / f"mcp-reaper-{target}.bridge-package-manifest.json"
    manifest = {
        "schema_version": 1,
        "name": PACKAGE_NAME,
        "version": version,
        "format": package_format,
        "source_commit": commit,
        "bridge_files": [
            {
                "source": {
                    "path": source.name,
                    "bytes": len(payload[source.name]),
                    "sha256": sha256_bytes(payload[source.name]),
                },
                "destination": _destination(source.name, category),
                "role": "bridge_entry" if source.name == ENTRY else "bridge_module",
            }
            for source in sources
        ],
    }
    if resolved_template:
        manifest["url_template"] = resolved_template
    if package_format == "ReaPack":
        manifest["source_identity"] = "generated-tree"
    if server_archive:
        manifest["server_archive"] = file_record(server_archive)
        manifest["server_target"] = target
    manifest_path.write_bytes(json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n")

    bridge_files_metadata = []
    for source in sources:
        data = payload[source.name]
        bridge_files_metadata.append({
            "source": {
                "path": source.name,
                "bytes": len(data),
                "sha256": sha256_bytes(data),
            },
            "destination": _destination(source.name, category),
            "role": "bridge_entry" if source.name == ENTRY else "bridge_module",
        })

    if companion_record["state"] == "available":
        server_record = file_record(server_archive)
    else:
        # A schema-valid placeholder keeps the blocked reason outside the file
        # digest: publication must not imply a companion was verified.
        placeholder = output / f"mcp-reaper-{target}.bridge-companion-unavailable.txt"
        placeholder.write_text(companion_record["reason"] + "\n", encoding="utf-8")
        server_record = file_record(placeholder)

    metadata = build_package_metadata(
        version=version,
        package_format=package_format,
        author=author,
        manifest=file_record(manifest_path, relative=manifest_path.name),
        bridge_files=bridge_files_metadata,
        server_archive=server_record,
        server_target=target,
        source_commit_value=commit,
        reapack_category=category if package_format == "ReaPack" else None,
    )
    metadata_path = output / f"mcp-reaper-{target}.bridge-package.json"
    metadata_path.write_bytes(json.dumps(metadata, indent=2, sort_keys=True).encode("utf-8") + b"\n")

    report["package"] = package_record
    report["metadata"] = file_record(metadata_path, relative=metadata_path.name)
    report["manifest"] = file_record(manifest_path, relative=manifest_path.name)
    companion_path = output / f"mcp-reaper-{target}.bridge-companion.json"
    companion_path.write_bytes(json.dumps(report, indent=2, sort_keys=True).encode("utf-8") + b"\n")
    report["companion_record"] = file_record(companion_path, relative=companion_path.name)

    if public and report["public"]["state"] != "verified":
        reason = report["public"].get("reason") or report["indexer"].get(
            "reason", "hosted source verification did not complete")
        raise PackageError("Public ReaPack publication refused: " + reason)
    if strict and report["state"] == "failed":
        raise PackageError("Distribution validation failed: " + report["indexer"]["reason"])
    if strict and report["blocked"]:
        reasons = []
        if "indexer" in report["blocked"]:
            reasons.append(report["indexer"]["reason"])
        if "companion" in report["blocked"]:
            reasons.append(report["companion"]["reason"])
        if "reaperpkg_native_import" in report["blocked"]:
            reasons.append(report["native_import"]["reason"])
        if "public_hosted_bytes" in report["blocked"]:
            reasons.append(report["public"]["reason"])
        raise PackageError("Distribution prerequisites are blocked: " + " ".join(reasons))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("ReaPack", "ReaperPkg"), default="ReaPack")
    parser.add_argument("--output")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--worker-manifest", help="Write the versioned artifact-worker manifest here.")
    operation.add_argument("--verify-reapack-tree", type=Path, help="Validate a generated ReaPack tree.")
    operation.add_argument("--verify-reapack-archive", type=Path, help="Validate a downloaded ReaPack archive.")
    operation.add_argument("--universal-reaperpkg", action="store_true",
                           help="Build and verify the universal .ReaperPkg from --packages-dir.")
    operation.add_argument("--verify-universal-reaperpkg", type=Path,
                           help="Validate an existing universal .ReaperPkg.")
    parser.add_argument("--packages-dir", type=Path,
                        help="Directory containing target archives and bootstrap extensions.")
    parser.add_argument("--targets", nargs="+",
                        help="Override target list for --universal-reaperpkg / --verify-universal-reaperpkg.")
    parser.add_argument("--clean", action="store_true",
                        help="Require clean-tree embedded build identities.")
    parser.add_argument("--worker-executable", help="Companion executable for --worker-manifest.")
    parser.add_argument("--worker-owner", default="package-archive")
    parser.add_argument("--expected-source-sha256")
    parser.add_argument("--bridge-dir", default=str(ROOT / "bridge"))
    parser.add_argument("--version")
    parser.add_argument("--author", default="Albert Shefner")
    parser.add_argument("--source-commit")
    parser.add_argument("--server-archive")
    parser.add_argument("--server-target")
    parser.add_argument("--category", default=CATEGORY)
    parser.add_argument(
        "--indexer", help="Pinned reapack-index executable (default: PATH or REAPACK_INDEX); "
        "Windows also accepts .rb and .py entry points run directly by their interpreter.")
    parser.add_argument("--url-template", help="ReaPack download URL template (default: file://<generated repo>/$path).")
    parser.add_argument("--public", action="store_true",
                        help="Release mode: require an https hosted template and verify hosted bytes.")
    parser.add_argument("--strict", action="store_true", help="Fail when a prerequisite is blocked.")
    arguments = parser.parse_args(argv)
    try:
        if arguments.verify_universal_reaperpkg is not None:
            report = verify_universal_reaperpkg(
                arguments.verify_universal_reaperpkg,
                version=arguments.version,
                expected_targets=tuple(arguments.targets) if arguments.targets else TARGETS,
                bridge_dir=Path(arguments.bridge_dir) if arguments.bridge_dir else None,
                clean=arguments.clean,
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if arguments.universal_reaperpkg:
            if not arguments.packages_dir or not arguments.output:
                raise PackageError("--universal-reaperpkg requires --packages-dir and --output.")
            commit = source_commit(supplied=arguments.source_commit) \
                if arguments.source_commit else None
            report = build_universal_reaperpkg(
                packages_dir=arguments.packages_dir,
                output_dir=arguments.output,
                bridge_dir=Path(arguments.bridge_dir),
                version=arguments.version,
                author=arguments.author,
                targets=tuple(arguments.targets) if arguments.targets else TARGETS,
                source_commit_value=commit,
                clean=arguments.clean,
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if arguments.verify_reapack_tree is not None or arguments.verify_reapack_archive is not None:
            report = verify_reapack_publication(
                tree=arguments.verify_reapack_tree, archive=arguments.verify_reapack_archive,
                url_template=arguments.url_template, public=arguments.public,
                commit=source_commit(supplied=arguments.source_commit),
                version=arguments.version or package_version(), bridge_dir=arguments.bridge_dir,
                category=arguments.category)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if arguments.worker_manifest:
            if not arguments.worker_executable:
                raise PackageError("--worker-manifest requires --worker-executable.")
            version = arguments.version or package_version()
            commit = source_commit(supplied=arguments.source_commit) \
                if arguments.source_commit else None
            target = arguments.server_target or default_target()
            owner = ({"kind": "package-archive", "name": PACKAGE_NAME}
                     if arguments.worker_owner == "package-archive"
                     else {"kind": arguments.worker_owner})
            manifest = write_worker_manifest(
                arguments.worker_manifest, arguments.worker_executable,
                target=target, version=version, source_commit_value=commit,
                expected_source_sha256=arguments.expected_source_sha256, owner=owner)
            print(json.dumps(manifest, indent=2, sort_keys=True))
            return 0
        if not arguments.output:
            raise PackageError("--output is required unless --worker-manifest is used.")
        report = build(
            output=arguments.output,
            bridge_dir=Path(arguments.bridge_dir),
            version=arguments.version,
            author=arguments.author,
            package_format=arguments.format,
            source_commit_value=arguments.source_commit,
            server_archive=arguments.server_archive,
            server_target=arguments.server_target,
            category=arguments.category,
            indexer=arguments.indexer,
            url_template=arguments.url_template,
            public=arguments.public,
            strict=arguments.strict,
        )
    except (PackageError, OSError) as error:
        print(json.dumps({"state": "failed", "reason": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
