#!/usr/bin/env python3
"""Normative MCP_REAPER_SOURCE_TREE_V2 source-tree digest.

This is the production Python counterpart of ``build.rs``.  It intentionally
does not import test fixtures.  The algorithm hashes the exact Git-visible
source set (tracked/untracked, including tracked deletions and contained
symlinks) or, without a matching repository root, a full worktree walk with the
same generated-path exclusions.

Digest framing, matching build.rs byte-for-byte:
  domain b"MCP_REAPER_SOURCE_TREE_V2\\0"
  for each relative path sorted as UTF-8:
    u64le(len(path)) path
    "F" u32le(mode) u64le(size) bytes           regular file
    "L" u64le(target-path-len) target-path u32le(target-mode)
        u64le(target-size) target-bytes          contained symlink
    "D"                                          tracked but deleted
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import struct
import subprocess


SOURCE_DOMAIN = b"MCP_REAPER_SOURCE_TREE_V2\0"
EXCLUDED_TREES = (
    ".git", "target", "dist", "native-evidence", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv", "venv",
    "htmlcov",
)


class ProvenanceError(RuntimeError):
    """The source tree cannot be authenticated exactly."""


def _u64(value):
    return struct.pack("<Q", value)


def _u32(value):
    return struct.pack("<I", value)


def _mode(path, *, follow_symlinks=False):
    if os.name != "posix":
        return 0
    return os.stat(path, follow_symlinks=follow_symlinks).st_mode & 0o777


def _excluded(path):
    path = path[2:] if path.startswith("./") else path
    if any(path == name or path.startswith(name + "/") for name in EXCLUDED_TREES):
        return True
    if path.endswith((".pyc", ".pyo")) or path == ".coverage":
        return True
    if path == ".DS_Store" or path.endswith("/.DS_Store"):
        return True
    return any(part in {"__pycache__", "node_modules"} for part in path.split("/"))


def _run_git(root, args):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False,
        )
    except OSError as error:
        raise ProvenanceError(f"Git is unavailable: {error}") from error
    return result


def _git_root(root):
    root = Path(root).resolve(strict=True)
    try:
        result = _run_git(root, ["rev-parse", "--show-toplevel"])
    except ProvenanceError:
        return None
    if result.returncode != 0:
        return None
    try:
        top = Path(result.stdout.decode("utf-8").strip()).resolve(strict=True)
    except (UnicodeDecodeError, OSError):
        return None
    return top if top == root else None


def _git_paths(root):
    try:
        result = _run_git(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    except ProvenanceError:
        return None
    if result.returncode != 0:
        return None
    paths = set()
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        try:
            path = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ProvenanceError(f"Git reported a non-UTF-8 source path: {error}") from error
        if "\\" in path:
            raise ProvenanceError(f"Source path contains a backslash: {path!r}")
        if not _excluded(path):
            paths.add(path)
    return paths


def _walk_paths(root):
    root = Path(root)
    paths = set()

    def walk(directory):
        try:
            entries = list(os.scandir(directory))
        except OSError as error:
            raise ProvenanceError(f"Cannot read source directory {directory}: {error}") from error
        for entry in entries:
            path = Path(entry.path)
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError as error:
                raise ProvenanceError(f"Source path escapes the source root: {path}") from error
            if "\\" in relative:
                raise ProvenanceError(f"Source path contains a backslash: {relative!r}")
            if _excluded(relative):
                continue
            try:
                metadata = os.lstat(path)
            except OSError as error:
                raise ProvenanceError(f"Cannot stat source path {relative}: {error}") from error
            if stat.S_ISDIR(metadata.st_mode):
                walk(path)
            elif stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                paths.add(relative)
            else:
                raise ProvenanceError(f"Source path is a special file: {relative}")

    walk(root)
    return paths


def source_paths(root):
    root = Path(root).resolve(strict=True)
    top = _git_root(root)
    if top is not None:
        paths = _git_paths(root)
        if paths is not None:
            return paths
    return _walk_paths(root)


def canonical_source_digest(root):
    root = Path(root).resolve(strict=True)
    canonical_root = root
    digest = hashlib.sha256()
    digest.update(SOURCE_DOMAIN)
    for relative in sorted(source_paths(root)):
        try:
            relative_bytes = relative.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ProvenanceError(f"Source path is not valid UTF-8: {relative!r}") from error
        digest.update(_u64(len(relative_bytes)))
        digest.update(relative_bytes)
        path = root / relative
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            digest.update(b"D")
            continue
        except OSError as error:
            raise ProvenanceError(f"Cannot stat source path {relative}: {error}") from error
        if stat.S_ISLNK(metadata.st_mode):
            try:
                target = Path(os.readlink(path))
            except OSError as error:
                raise ProvenanceError(f"Cannot read source symlink {relative}: {error}") from error
            resolved = target if target.is_absolute() else path.parent / target
            try:
                canonical = resolved.resolve(strict=True)
            except OSError as error:
                raise ProvenanceError(f"Cannot resolve source symlink {relative}: {error}") from error
            try:
                canonical.relative_to(canonical_root)
            except ValueError as error:
                raise ProvenanceError(f"Source symlink escapes the repository: {relative}") from error
            try:
                target_metadata = os.stat(canonical)
            except OSError as error:
                raise ProvenanceError(f"Cannot stat source symlink target {relative}: {error}") from error
            if not stat.S_ISREG(target_metadata.st_mode):
                raise ProvenanceError(f"Source symlink must target a regular file: {relative}")
            try:
                target_relative = canonical.relative_to(canonical_root).as_posix()
                target_relative.encode("utf-8")
            except (ValueError, UnicodeEncodeError) as error:
                raise ProvenanceError(f"Source symlink target is not a UTF-8 contained path: {relative}") from error
            if "\\" in target_relative:
                raise ProvenanceError(f"Source symlink target contains a backslash: {relative}")
            try:
                data = canonical.read_bytes()
            except OSError as error:
                raise ProvenanceError(f"Cannot read source symlink target {relative}: {error}") from error
            target_bytes = target_relative.encode("utf-8")
            digest.update(b"L")
            digest.update(_u64(len(target_bytes)))
            digest.update(target_bytes)
            digest.update(_u32(_mode(canonical)))
            digest.update(_u64(len(data)))
            digest.update(data)
        elif stat.S_ISREG(metadata.st_mode):
            try:
                data = path.read_bytes()
            except OSError as error:
                raise ProvenanceError(f"Cannot read source file {relative}: {error}") from error
            digest.update(b"F")
            digest.update(_u32(_mode(path)))
            digest.update(_u64(len(data)))
            digest.update(data)
        else:
            raise ProvenanceError(f"Source path is not a regular file: {relative}")
    return digest.hexdigest()


def snapshot_files(directory):
    """Snapshot regular flat files for post-copy byte/mode/type checks."""
    directory = Path(directory)
    snapshot = {}
    for entry in sorted(os.scandir(directory), key=lambda item: item.name):
        path = Path(entry.path)
        metadata = os.lstat(path)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ProvenanceError(f"Copied source must be a regular file: {entry.name}")
        try:
            data = path.read_bytes()
        except OSError as error:
            raise ProvenanceError(f"Cannot read copied source {entry.name}: {error}") from error
        snapshot[entry.name] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
            "mode": metadata.st_mode & 0o777,
        }
    return snapshot
