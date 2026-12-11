#!/usr/bin/env python3
"""Install, upgrade, uninstall and recover a managed mcp-reaper bridge.

Startup integration is opt-in.  By default the helper only copies the bridge
payload and writes a receipt under ``<resource>/.mcp-reaper/``.  ``--startup``
adds one uniquely delimited block to ``Scripts/__startup.lua`` while preserving
every byte outside that block (BOM, newlines, comments and unrelated code).

Transactions are staged on the destination volume, serialized with an OS file
lock and journaled.  A retry resumes only when each recorded preimage/target
digest still matches.  Upgrades and uninstalls remove only files whose current
digest equals the digest recorded in this installation's receipt.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


SCRIPT_DIRECTORY = Path(__file__).resolve().parent
if str(SCRIPT_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIRECTORY))
if __name__ == "__main__":
    sys.dont_write_bytecode = True
import source_provenance


PACKAGE_NAME = "mcp-reaper"
SCHEMA_VERSION = 1
TRANSACTION_SCHEMA_VERSION = 2
RECEIPT_RELATIVE = (".mcp-reaper", "install-receipt.json")
TRANSACTION_RELATIVE = (".mcp-reaper", "transactions")
MAIN_RECEIPT = "/".join(RECEIPT_RELATIVE)
PAYLOAD_ROOT = "Scripts/mcp-reaper"
STARTUP_RELATIVE = "Scripts/__startup.lua"
ENTRY = "mcp_reaper_bridge.lua"
WORKER_MANIFEST_RELATIVE = "Scripts/mcp-reaper/artifact-worker.json"
WORKER_BIN_DIR = "Scripts/mcp-reaper/bin"
WORKER_RECEIPT_RELATIVE = (".mcp-reaper", "artifact-worker-receipt.json")
WORKER_RECEIPT = "/".join(WORKER_RECEIPT_RELATIVE)
WORKER_MANIFEST_NAME = "artifact-worker.json"
WORKER_MANIFEST_KIND = "mcp-reaper-artifact-worker"
WORKER_PROTOCOL = 1
WORKER_EXECUTABLE_NAMES = {"mcp-reaper", "mcp-reaper-worker", "mcp-reaper.exe", "mcp-reaper-worker.exe"}
WORKER_CONTROL_LIMIT = 16 * 1024
WORKER_MODULE_LIMIT = 4 * 1024 * 1024
WORKER_EXECUTABLE_LIMIT = 128 * 1024 * 1024
POSIX_WORKER_VERIFIER = Path("/usr/bin/perl")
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
FILE_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*\.lua$")
PATH_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$")
DESTINATION_RE = re.compile(r"^Scripts/mcp-reaper/[A-Za-z0-9_-][A-Za-z0-9._-]*\.lua$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
TRANSACTION_ID_RE = re.compile(r"^[a-f0-9]{32}$")
INSTALL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}$")
MANAGED_STARTUP = {"inserted", "existing_managed"}
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
BEGIN_RE = re.compile(r"^-- mcp-reaper managed startup v1 BEGIN ([^\r\n]*)\r?$", re.MULTILINE)
END_RE = re.compile(r"^-- mcp-reaper managed startup v1 END ([^\r\n]*)\r?$", re.MULTILINE)
BOM = b"\xef\xbb\xbf"
WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
}


class Conflict(RuntimeError):
    """A precondition or recovery digest failed; nothing unsafe was replaced."""


class MissingPrerequisite(RuntimeError):
    """The caller did not supply a required local prerequisite."""


@lru_cache(maxsize=1)
def _windows_filesystem():
    return _WindowsFilesystem()


class _WindowsFilesystem:
    """Non-following Windows handles and the installer/driver private ACL."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w

        self.ctypes = ctypes
        self.dword = w.DWORD
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        security = ctypes.WinDLL("advapi32", use_last_error=True)
        pointer = ctypes.c_void_p
        out_pointer = ctypes.POINTER(pointer)

        def bind(library, name, result, *arguments):
            function = getattr(library, name)
            function.restype = result
            function.argtypes = arguments
            return function

        class FileTagInfo(ctypes.Structure):
            _fields_ = [("attributes", w.DWORD), ("tag", w.DWORD)]

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [("length", w.DWORD), ("descriptor", pointer), ("inherit", w.BOOL)]

        self.file_tag_info = FileTagInfo
        self.security_attributes = SecurityAttributes
        self.open_file = bind(kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                              pointer, w.DWORD, w.DWORD, w.HANDLE)
        self.file_info = bind(kernel, "GetFileInformationByHandleEx", w.BOOL,
                              w.HANDLE, ctypes.c_int, pointer, w.DWORD)
        self.close_handle = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self.local_free = bind(kernel, "LocalFree", pointer, pointer)
        self.create_directory = bind(kernel, "CreateDirectoryW", w.BOOL, w.LPCWSTR,
                                     ctypes.POINTER(SecurityAttributes))
        self.get_process = bind(kernel, "GetCurrentProcess", w.HANDLE)
        self.open_token = bind(security, "OpenProcessToken", w.BOOL,
                               w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE))
        self.token_info = bind(security, "GetTokenInformation", w.BOOL,
                               w.HANDLE, ctypes.c_int, pointer, w.DWORD, ctypes.POINTER(w.DWORD))
        self.get_security = bind(security, "GetSecurityInfo", w.DWORD, w.HANDLE, ctypes.c_int,
                                 w.DWORD, out_pointer, out_pointer, out_pointer, out_pointer, out_pointer)
        self.get_ace = bind(security, "GetAce", w.BOOL, pointer, w.DWORD, out_pointer)
        self.sid_to_string = bind(security, "ConvertSidToStringSidW", w.BOOL, pointer, out_pointer)
        self.descriptor_from_string = bind(
            security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL,
            w.LPCWSTR, w.DWORD, out_pointer, ctypes.POINTER(w.DWORD))
        self.user_sid = self._current_sid(w.HANDLE)
        # SYSTEM and Administrators can already bypass file permissions.
        self.trusted_sids = {self.user_sid, "S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4"}

    def _error(self, code=None):
        return self.ctypes.WinError(self.ctypes.get_last_error() if code is None else code)

    def _sid_string(self, sid):
        ctypes = self.ctypes
        text = ctypes.c_void_p()
        if not sid or not self.sid_to_string(sid, ctypes.byref(text)):
            raise self._error()
        try:
            return ctypes.wstring_at(text)
        finally:
            self.local_free(text)

    def _current_sid(self, handle_type):
        ctypes = self.ctypes
        token = handle_type()
        if not self.open_token(self.get_process(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            raise self._error()
        try:
            size = self.dword()
            self.token_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
            buffer = ctypes.create_string_buffer(size.value)
            if not self.token_info(token, 1, buffer, size, ctypes.byref(size)):
                raise self._error()
            # TOKEN_USER begins with a SID_AND_ATTRIBUTES, whose first field is the SID.
            return self._sid_string(ctypes.c_void_p.from_buffer(buffer))
        finally:
            self.close_handle(token)

    def mkdir_private(self, path):
        ctypes = self.ctypes
        descriptor = ctypes.c_void_p()
        sddl = f"O:{self.user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{self.user_sid})"
        if not self.descriptor_from_string(sddl, 1, ctypes.byref(descriptor), None):
            raise self._error()
        try:
            attributes = self.security_attributes(ctypes.sizeof(self.security_attributes), descriptor, False)
            if not self.create_directory(str(path), ctypes.byref(attributes)):
                raise self._error()
        finally:
            self.local_free(descriptor)

    @contextmanager
    def open(self, path, *, directory, private=False):
        ctypes = self.ctypes
        # A LIST_DIRECTORY handle participates in share checks. Deny delete
        # sharing so a checked parent cannot be renamed or unlinked while a
        # child pathname is in use. Child mutations require write sharing.
        access = 0x81 if directory else 0x80000000  # LIST_DIRECTORY|READ_ATTRIBUTES / GENERIC_READ
        if private:
            access |= 0x20000  # READ_CONTROL
        handle = self.open_file(str(path), access, 3 if directory else 1, None, 3, 0x02200000, None)
        if handle == ctypes.c_void_p(-1).value:  # OPEN_EXISTING, BACKUP_SEMANTICS|OPEN_REPARSE_POINT
            raise self._error()
        try:
            info = self.file_tag_info()
            if not self.file_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise self._error()
            if info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise Conflict(f"Refusing to follow a symbolic link or reparse point: {path}")
            if bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory:
                raise Conflict(f"Unexpected filesystem object type: {path}")
            if private:
                self.check_private(handle, path, read_public=private == "read")
            yield handle
        finally:
            self.close_handle(handle)

    def check_private(self, handle, path, *, read_public=False):
        ctypes = self.ctypes
        owner, dacl, descriptor = (ctypes.c_void_p() for _ in range(3))
        error = self.get_security(handle, 1, 5, ctypes.byref(owner), None,
                                  ctypes.byref(dacl), None, ctypes.byref(descriptor))
        if error:
            raise self._error(error)
        try:
            allowed = 0xA01200A9 if read_public else 0  # generic read/execute and file read/traverse
            if not dacl or self._sid_string(owner) != self.user_sid:
                raise Conflict(f"Private state is not owned and restricted to this user: {path}")
            # Standard ACL header: revision, reserved, size, ACE count, reserved.
            ace_count = ctypes.c_ushort.from_address(dacl.value + 4).value
            for index in range(ace_count):
                ace = ctypes.c_void_p()
                if not self.get_ace(dacl, index, ctypes.byref(ace)):
                    raise self._error()
                ace_type = ctypes.c_ubyte.from_address(ace.value).value
                if ace_type in (1, 6, 10, 12):  # access-denied ACEs cannot authorize access
                    continue
                if ace_type == 0:  # ACCESS_ALLOWED_ACE: header, mask, SID
                    mask = self.dword.from_address(ace.value + 4).value
                    if not mask & ~allowed or self._sid_string(ace.value + 8) in self.trusted_sids:
                        continue
                raise Conflict(f"Private state grants access to an untrusted principal: {path}")
        finally:
            self.local_free(descriptor)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _json_bytes(value):
    return json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"


def _json_object(data, label):
    def unique_fields(items):
        result = dict(items)
        if len(result) != len(items):
            raise Conflict(f"{label} contains duplicate JSON fields.")
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Conflict(f"{label} is not valid UTF-8 JSON.") from error
    if not isinstance(value, dict):
        raise Conflict(f"{label} is not a JSON object.")
    return value


def _valid_digest(value):
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _newline_for(text):
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return ("crlf", "\r\n") if crlf and crlf >= lf else ("lf", "\n")


def _lua_long_bracket(value):
    if "\n" in value or "\r" in value:
        raise Conflict("The installed bridge path contains a newline and cannot be referenced from startup.")
    for level in range(0, 32):
        equals = "=" * level
        if f"]{equals}]" not in value:
            return f"[{equals}[{value}]{equals}]"
    raise Conflict("The installed bridge path cannot be represented as a Lua long string.")


def _startup_block(install_id, entry_path, newline):
    key = "__mcp_reaper_startup_" + sha256_bytes(install_id.encode("utf-8"))[:16]
    lines = [
        f"-- mcp-reaper managed startup v1 BEGIN {install_id}",
        "-- Generated by scripts/install-bridge.py. Do not edit inside this block.",
        "do",
        f'    if not _G["{key}"] then',
        f'        _G["{key}"] = true',
        f"        local ok, problem = pcall(dofile, {_lua_long_bracket(str(entry_path))})",
        '        if not ok then reaper.ShowConsoleMsg("mcp-reaper startup: " .. tostring(problem) .. "\\n") end',
        "    end",
        "end",
        f"-- mcp-reaper managed startup v1 END {install_id}",
    ]
    return (newline.join(lines) + newline).encode("utf-8")


class StartupSnapshot:
    def __init__(self, exists, data=None):
        self.exists = exists
        self.data = data
        self.bom = bool(data and data.startswith(BOM))
        self.payload = data[len(BOM):] if self.bom else data
        self.encoding_error = False
        if self.payload is not None:
            try:
                self.text = self.payload.decode("utf-8")
            except UnicodeDecodeError:
                self.text = None
                self.encoding_error = True
        else:
            self.text = None
        self.newline_label, self.newline = _newline_for(self.text or "")
        self.begins = list(BEGIN_RE.finditer(self.text or ""))
        self.ends = list(END_RE.finditer(self.text or ""))
        self.block = None
        self.block_start = None
        self.block_end = None
        if len(self.begins) == 1 and len(self.ends) == 1:
            begin = self.begins[0]
            end = self.ends[0]
            if begin.end() <= end.start() and begin.group(1) == end.group(1):
                line_end = end.end()
                if self.text.startswith("\n", line_end):
                    line_end += 1
                self.block_start = begin.start()
                self.block_end = line_end
                self.block = self.text[self.block_start:self.block_end].encode("utf-8")
            else:
                raise Conflict("Scripts/__startup.lua has mismatched or edited mcp-reaper markers.")
        elif len(self.begins) or len(self.ends):
            raise Conflict(
                "Scripts/__startup.lua must contain exactly one complete mcp-reaper managed block; "
                f"found {len(self.begins)} begin and {len(self.ends)} end markers."
            )

    def receipt(self, state, original_file, before_sha256, block=None):
        receipt = {"state": state, "original_file": original_file}
        if original_file == "present":
            if not before_sha256:
                raise Conflict("A present original startup file requires its preimage digest.")
            receipt["before_sha256"] = before_sha256
        if state in MANAGED_STARTUP:
            if block is None:
                raise Conflict("A managed startup state requires the exact block digest.")
            receipt["block_sha256"] = sha256_bytes(block)
            receipt["newline"] = self.newline_label
            receipt["encoding"] = "utf8_bom" if self.bom else "utf8"
        return receipt


def _encode_startup(snapshot, text):
    return (BOM if snapshot.bom else b"") + text.encode("utf-8")


def _plan_startup(snapshot, mode, *, install_id, entry_path, prior):
    """Return ``(target_data, receipt, delete_file)`` for one startup choice."""
    prior = prior or {}
    prior_state = prior.get("state", "disabled")
    if snapshot.encoding_error:
        if mode in {"enable", "disable"} or prior_state in MANAGED_STARTUP:
            raise Conflict(
                "Scripts/__startup.lua is not valid UTF-8; leave it untouched and resolve the encoding conflict."
            )
        original_file = "present"
        return snapshot.data, snapshot.receipt(
            "disabled", original_file, sha256_bytes(snapshot.data)), False
    if snapshot.block is not None:
        if prior_state not in MANAGED_STARTUP or not prior.get("block_sha256"):
            raise Conflict("Scripts/__startup.lua contains an unowned mcp-reaper block.")
        if sha256_bytes(snapshot.block) != prior["block_sha256"]:
            raise Conflict("The managed startup block was edited; refusing to replace or remove it.")
        if snapshot.begins[0].group(1) != install_id:
            raise Conflict("The managed startup block belongs to a different installation identity.")
    elif prior_state in MANAGED_STARTUP:
        raise Conflict("The receipt expects a managed startup block but Scripts/__startup.lua has none.")

    original_file = prior.get("original_file")
    before_sha = prior.get("before_sha256")
    if snapshot.exists and original_file is None:
        original_file = "present"
        before_sha = sha256_bytes(snapshot.data)
    elif not snapshot.exists and original_file is None:
        original_file = "absent"
        before_sha = None
    if original_file == "absent":
        before_sha = None

    generated = _startup_block(install_id, entry_path, snapshot.newline)
    generated_text = generated.decode("utf-8")
    prior_block = snapshot.block.decode("utf-8") if snapshot.block is not None else None

    if mode == "enable":
        if snapshot.block is not None:
            if prior_block == generated_text:
                target = snapshot.data
            else:
                target = _encode_startup(
                    snapshot,
                    snapshot.text[:snapshot.block_start] + generated_text + snapshot.text[snapshot.block_end:],
                )
            return target, snapshot.receipt("existing_managed", original_file, before_sha, generated), False
        existing = snapshot.text or ""
        if existing.startswith("#"):
            first_newline = existing.find("\n")
            if first_newline < 0:
                raise Conflict(
                    "Scripts/__startup.lua contains only a shebang without a final newline; "
                    "add a newline or remove the shebang before opting in to startup integration.")
            offset = first_newline + 1
        else:
            offset = 0
        target = _encode_startup(snapshot, existing[:offset] + generated_text + existing[offset:])
        return target, snapshot.receipt("inserted", original_file, before_sha, generated), False

    if mode == "disable":
        if snapshot.block is None:
            return snapshot.data if snapshot.exists else None, snapshot.receipt(
                "disabled", original_file, before_sha), not snapshot.exists
        target = _encode_startup(
            snapshot, snapshot.text[:snapshot.block_start] + snapshot.text[snapshot.block_end:]
        )
        delete = original_file == "absent" and target == b""
        return (None if delete else target), snapshot.receipt(
            "disabled", original_file, before_sha), delete

    if mode == "preserve":
        if snapshot.block is not None:
            return snapshot.data, snapshot.receipt(
                "existing_managed", original_file, before_sha, snapshot.block), False
        return snapshot.data if snapshot.exists else None, snapshot.receipt(
            "disabled", original_file, before_sha), not snapshot.exists

    raise Conflict(f"Unknown startup mode: {mode!r}")


def _validate_relative(relative, pattern=PATH_RE):
    if not isinstance(relative, str) or not pattern.fullmatch(relative):
        raise Conflict(f"Unsafe resource-relative path: {relative!r}")
    if relative.split("/")[-1].split(".")[0].lower() in WINDOWS_RESERVED:
        raise Conflict(f"Resource-relative path is reserved on Windows: {relative!r}")
    return relative


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _metadata(path):
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return None
    if _is_link(info):
        raise Conflict(f"Refusing to follow a symbolic link or reparse point: {path}")
    return info


def _contained_path(root, parts, *, directory=False):
    current = Path(root)
    _metadata(current)
    for index, part in enumerate(parts):
        if not part or part in {".", ".."} or "/" in part or "\\" in part:
            raise Conflict(f"Unsafe resource path component: {part!r}")
        current /= part
        info = _metadata(current)
        if info is None:
            continue
        if directory or index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise Conflict(f"Expected a directory: {current}")
        elif not stat.S_ISREG(info.st_mode):
            raise Conflict(f"Expected a regular file: {current}")
    return current


def _safe_join(root, relative, *, directory=False):
    return _contained_path(root, _validate_relative(relative).split("/"), directory=directory)


def _assert_no_link_components(path, anchor):
    anchor = Path(os.path.abspath(anchor))
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(anchor)
    except ValueError as error:
        raise Conflict(f"Path escapes its documented source root: {path}") from error
    _metadata(anchor)
    current = anchor
    for part in relative.parts:
        current /= part
        _metadata(current)
    return path, relative


@contextmanager
def _directory_handle(anchor, parts, *, create=False, companion=False):
    """Keep Unix operations relative, and Windows parent names pinned."""
    if os.name == "nt":
        filesystem = _windows_filesystem()
        anchor = Path(os.path.abspath(anchor))
        current = Path(anchor.anchor)
        with ExitStack() as stack:
            stack.enter_context(filesystem.open(
                current, directory=True, private="read" if companion and current == anchor else False))
            for index, part in enumerate((*anchor.parts[1:], *parts)):
                current /= part
                below_anchor = index >= len(anchor.parts) - 1
                private = below_anchor and current.relative_to(anchor).parts[0] == ".mcp-reaper"
                if private and current == anchor / ".mcp-reaper":
                    private = "read"  # match an older, readable private-state parent
                if companion and current.is_relative_to(anchor) and not private:
                    private = "read"
                try:
                    stack.enter_context(filesystem.open(current, directory=True, private=private))
                except FileNotFoundError:
                    if not create or not below_anchor:
                        raise
                    try:
                        filesystem.mkdir_private(current)
                    except FileExistsError:
                        pass  # validate the winning directory from its own handle
                    stack.enter_context(filesystem.open(current, directory=True, private=private))
            yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(anchor, flags)
    try:
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, mode=0o700, dir_fd=descriptor)
                os.fsync(descriptor)
                child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _file_mode(info):
    return stat.S_IMODE(info.st_mode) if os.name != "nt" else None


def _check_private(info, path, *, directory=False, allowed_permissions=0):
    correct_type = stat.S_ISDIR if directory else stat.S_ISREG
    if info is None or not correct_type(info.st_mode) or (not directory and info.st_nlink != 1):
        raise Conflict(f"Expected a private {'directory' if directory else 'regular file'}: {path}")
    if os.name == "nt":
        with _windows_filesystem().open(
                path, directory=directory, private="read" if allowed_permissions else True):
            return
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077 & ~allowed_permissions:
        raise Conflict(f"Private state is not owned and restricted to this user: {path}")


def _read_file(path, anchor, *, private=False):
    """Read a file and its mode from the same non-following handle."""
    path, relative = _assert_no_link_components(path, anchor)
    if not relative.parts:
        raise Conflict(f"Expected a regular file below {anchor}: {path}")
    info = _metadata(path)
    if info is None:
        return None, None
    if not stat.S_ISREG(info.st_mode):
        raise Conflict(f"Expected a regular file: {path}")
    try:
        with _directory_handle(anchor, relative.parts[:-1]) as parent, ExitStack() as pinned_file:
            if parent is None:
                pinned_file.enter_context(_windows_filesystem().open(
                    path, directory=False, private=private))
                handle = path.open("rb")
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                handle = os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb")
            with handle:
                actual = os.fstat(handle.fileno())
                if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(info, actual):
                    raise Conflict(f"File changed while it was opened: {path}")
                if private and actual.st_nlink != 1:
                    raise Conflict(f"Expected a private regular file: {path}")
                if private and parent is not None:
                    _check_private(actual, path)
                data = handle.read()
                final = os.fstat(handle.fileno())
                if (actual.st_mtime_ns, actual.st_ctime_ns, actual.st_size) != (
                        final.st_mtime_ns, final.st_ctime_ns, final.st_size):
                    raise Conflict(f"File changed while it was read: {path}")
                return data, _file_mode(final)
    except OSError as error:
        raise Conflict(f"File cannot be read securely: {path}: {error}") from error


def _secure_read(path, anchor):
    data, _ = _read_file(path, anchor)
    if data is None:
        raise Conflict(f"File is missing: {path}")
    return data


def _destination(resource, relative):
    if relative == MAIN_RECEIPT:
        return _contained_path(resource, RECEIPT_RELATIVE)
    if relative == WORKER_RECEIPT:
        return _contained_path(resource, WORKER_RECEIPT_RELATIVE)
    return _safe_join(resource, relative)


def _resource_file(resource, relative, *, private=False):
    return _read_file(_destination(resource, relative), resource,
                      private=private or relative in {MAIN_RECEIPT, WORKER_RECEIPT})


def _atomic_replace(source, destination, *, source_dir=None, destination_dir=None):
    if source_dir is None:
        os.replace(source, destination)
    else:
        os.replace(Path(source).name, Path(destination).name,
                   src_dir_fd=source_dir, dst_dir_fd=destination_dir)


def _fsync_directory(path):
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write(path, data, mode=None):
    path = Path(path)
    if not path.parent.is_dir():
        raise Conflict(f"Destination parent is missing: {path.parent}")
    if path.is_symlink():
        raise Conflict(f"Refusing to replace a symbolic link: {path}")
    descriptor, temporary = tempfile.mkstemp(prefix=".mcp-reaper-tmp-", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            temporary.chmod(mode)
        _atomic_replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


class ResourceLock:
    """Serialize mutations without creating or changing any lock files."""

    def __init__(self, resource):
        self.resource = Path(resource)
        self.stack = ExitStack()

    def __enter__(self):
        with self.stack as stack:
            if os.name == "nt":
                stack.enter_context(self._windows_mutex())
                stack.enter_context(_directory_handle(self.resource, ()))
            else:
                import fcntl
                descriptor = stack.enter_context(_directory_handle(self.resource, ()))
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise Conflict("Another installer is already changing this resource directory.") from error
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    @contextmanager
    def _windows_mutex(self):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        name = f"Global\\mcp-reaper-install-{resource_identity(self.resource)}"
        handle = kernel.CreateMutexW(None, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            acquired = kernel.WaitForSingleObject(handle, 0)
            if acquired == 258:  # WAIT_TIMEOUT
                raise Conflict("Another installer is already changing this resource directory.")
            if acquired not in {0, 0x80}:  # WAIT_OBJECT_0 or WAIT_ABANDONED
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                kernel.ReleaseMutex(handle)
        finally:
            kernel.CloseHandle(handle)


def resource_identity(resource):
    canonical = os.path.normcase(os.path.realpath(str(resource)))
    return sha256_bytes(canonical.encode("utf-8"))


def _derived_install_id(identity):
    return f"{PACKAGE_NAME}-{identity[:16]}"


def manifest_digest(version, files):
    return sha256_bytes(canonical_json({
        "schema_version": 1,
        "name": PACKAGE_NAME,
        "version": version,
        "files": [
            {"destination": record.get("path", record.get("destination")),
             "sha256": record["sha256"], "kind": record["kind"]}
            for record in sorted(files, key=lambda item: item.get("path", item.get("destination")))
        ],
    }))


def validate_main_source(source):
    required = {
        "schema_version", "kind", "bridge_version", "worker_protocol", "target",
        "manifest_sha256", "executable_sha256", "build",
    }
    if not isinstance(source, dict) or set(source) != required:
        raise Conflict("Main install receipt source binding fields are invalid.")
    if type(source.get("schema_version")) is not int or source["schema_version"] != 1 \
            or source.get("kind") != "artifact-worker":
        raise Conflict("Main install receipt source binding has an unsupported schema/kind.")
    if not isinstance(source.get("bridge_version"), str) or not VERSION_RE.fullmatch(source["bridge_version"]):
        raise Conflict("Main install receipt source bridge_version is invalid.")
    if type(source.get("worker_protocol")) is not int or source["worker_protocol"] != WORKER_PROTOCOL \
            or source.get("target") not in TARGETS:
        raise Conflict("Main install receipt source protocol/target is invalid.")
    for field in ("manifest_sha256", "executable_sha256"):
        if not isinstance(source.get(field), str) or not SHA256_RE.fullmatch(source[field]):
            raise Conflict(f"Main install receipt source {field} is invalid.")
    build = source.get("build")
    if not isinstance(build, dict) or set(build) != {"version", "source_commit", "target", "source"}:
        raise Conflict("Main install receipt source build is invalid.")
    embedded = build.get("source")
    if not isinstance(embedded, dict) or set(embedded) != {"kind", "sha256", "base_commit", "dirty"}:
        raise Conflict("Main install receipt source identity is invalid.")
    base_commit = embedded.get("base_commit")
    if build.get("version") != source["bridge_version"] or build.get("target") != source["target"] \
            or build.get("source_commit") != base_commit \
            or embedded.get("kind") != BUILD_IDENTITY_KIND \
            or not isinstance(embedded.get("sha256"), str) or not SHA256_RE.fullmatch(embedded["sha256"]) \
            or not isinstance(embedded.get("dirty"), bool) \
            or (base_commit is not None and (not isinstance(base_commit, str)
                                             or not re.fullmatch(r"[a-f0-9]{40}", base_commit))):
        raise Conflict("Main install receipt source build/source identity is inconsistent.")
    return source


def validate_receipt(receipt):
    if not isinstance(receipt, dict):
        raise Conflict("Install receipt is not a JSON object.")
    required = {"schema_version", "install_id", "package_version", "resource_identity",
                "manifest_sha256", "owned_files", "startup"}
    allowed = required | {"source"}
    if not required <= set(receipt) or set(receipt) - allowed:
        raise Conflict(f"Install receipt fields are invalid: {sorted(set(receipt) ^ required)}")
    if "source" in receipt:
        validate_main_source(receipt["source"])
    if type(receipt["schema_version"]) is not int or receipt["schema_version"] != SCHEMA_VERSION:
        raise Conflict("Unsupported install receipt schema version.")
    if not isinstance(receipt["install_id"], str) or not INSTALL_ID_RE.fullmatch(receipt["install_id"]):
        raise Conflict("Install receipt has an invalid install_id.")
    if not isinstance(receipt["package_version"], str) or not 1 <= len(receipt["package_version"]) <= 128:
        raise Conflict("Install receipt has an invalid package_version.")
    for field in ("resource_identity", "manifest_sha256"):
        if not _valid_digest(receipt[field]):
            raise Conflict(f"Install receipt has an invalid {field}.")
    files = receipt["owned_files"]
    if not isinstance(files, list) or not 1 <= len(files) <= 1024:
        raise Conflict("Install receipt owned_files must contain 1-1024 entries.")
    seen = set()
    for record in files:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "kind"}:
            raise Conflict("Install receipt has an invalid owned_files entry.")
        _validate_relative(record["path"], DESTINATION_RE)
        key = record["path"].casefold()
        if key in seen or not _valid_digest(record["sha256"]) or record["kind"] not in (
                "bridge_entry", "bridge_module", "documentation"):
            raise Conflict("Install receipt has an invalid owned_files entry.")
        seen.add(key)
    if manifest_digest(receipt["package_version"], files) != receipt["manifest_sha256"]:
        raise Conflict("Install receipt manifest root digest does not match owned_files.")
    startup = receipt["startup"]
    if not isinstance(startup, dict):
        raise Conflict("Install receipt startup record is invalid.")
    if startup.get("state") not in ("disabled", "inserted", "existing_managed", "conflict"):
        raise Conflict("Install receipt has an invalid startup state.")
    if startup.get("original_file") not in ("present", "absent"):
        raise Conflict("Install receipt has an invalid startup original_file.")
    fields = {"state", "original_file"}
    if startup["state"] in MANAGED_STARTUP:
        fields.update(("block_sha256", "newline", "encoding"))
        if not _valid_digest(startup.get("block_sha256")) \
                or startup.get("newline") not in ("lf", "crlf") \
                or startup.get("encoding") not in ("utf8", "utf8_bom"):
            raise Conflict("Install receipt has an invalid startup encoding/newline.")
    if startup["original_file"] == "present":
        fields.add("before_sha256")
        if not _valid_digest(startup.get("before_sha256")):
            raise Conflict("Install receipt is missing the startup preimage digest.")
    if set(startup) != fields:
        raise Conflict("Install receipt carries unexpected startup fields.")
    return receipt


def _parse_receipt(data, *, worker=False):
    if data is None:
        return None
    if worker:
        return validate_worker_receipt(_json_object(data, "Artifact-worker receipt"))
    return validate_receipt(_json_object(data, "Install receipt"))


def _host_target():
    machine = platform.machine().lower()
    arm = machine in {"arm64", "aarch64"}
    x86 = machine in {"x86_64", "amd64"}
    if sys.platform == "darwin":
        return "aarch64-apple-darwin" if arm else \
               "x86_64-apple-darwin" if x86 else None
    if sys.platform.startswith("linux"):
        if arm:
            return "aarch64-unknown-linux-gnu"
        if x86:
            return "x86_64-unknown-linux-gnu"
        return None
    if os.name == "nt":
        return "aarch64-pc-windows-msvc" if arm else \
               "x86_64-pc-windows-msvc" if x86 else None
    return None


def _target_platform(target):
    return {
        "x86_64-unknown-linux-gnu": ("linux", "x86_64"),
        "aarch64-unknown-linux-gnu": ("linux", "arm64"),
        "x86_64-pc-windows-msvc": ("windows", "x86_64"),
        "aarch64-pc-windows-msvc": ("windows", "arm64"),
        "aarch64-apple-darwin": ("macos", "arm64"),
        "x86_64-apple-darwin": ("macos", "x86_64"),
    }.get(target)


def _binary_architecture(data):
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


def _worker_search_roots(payload_dir):
    payload = Path(os.path.abspath(Path(payload_dir).expanduser()))
    roots = []
    for root in (payload, payload.parent):
        root = Path(os.path.abspath(root))
        if root not in roots:
            roots.append(root)
    return roots


def _root_containing(path, roots):
    path = Path(os.path.abspath(Path(path).expanduser()))
    matches = [root for root in roots if path == root or root in path.parents]
    if not matches:
        raise Conflict(f"Source path is outside the documented archive/payload roots: {path}")
    return max(matches, key=lambda item: len(item.parts))


def extract_build_identity(data, *, expected_version=None, expected_target=None):
    occurrences = data.count(BUILD_IDENTITY_MARKER)
    if occurrences == 0:
        raise Conflict("Artifact-worker binary has no embedded build identity; refusing to use it.")
    if occurrences != 1:
        raise Conflict("Artifact-worker binary contains duplicate/conflicting build identity markers.")
    marker = data.find(BUILD_IDENTITY_MARKER)
    start = marker + len(BUILD_IDENTITY_MARKER)
    end = data.find(b"\n", start, start + BUILD_IDENTITY_MAX + 1)
    if end < 0 or end - start > BUILD_IDENTITY_MAX:
        raise Conflict("Embedded build identity is unterminated or exceeds 16 KiB.")
    try:
        identity = json.loads(data[start:end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise Conflict(f"Embedded build identity is not valid UTF-8 JSON: {error}") from error
    if not isinstance(identity, dict) or identity.get("schema_version") != 1:
        raise Conflict("Embedded build identity has an unsupported schema.")
    version = identity.get("version")
    target = identity.get("target")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise Conflict("Embedded build identity version is invalid.")
    if target not in TARGETS:
        raise Conflict("Embedded build identity target is invalid.")
    source = identity.get("source")
    if not isinstance(source, dict):
        raise Conflict("Embedded build identity has no source object.")
    if source.get("kind") != BUILD_IDENTITY_KIND:
        raise Conflict(f"Embedded build identity source.kind must be {BUILD_IDENTITY_KIND!r}.")
    if not isinstance(source.get("sha256"), str) or not SHA256_RE.fullmatch(source["sha256"]):
        raise Conflict("Embedded build identity source.sha256 is invalid.")
    base_commit = source.get("base_commit")
    if base_commit is not None and (not isinstance(base_commit, str)
                                    or not re.fullmatch(r"[a-f0-9]{40}", base_commit)):
        raise Conflict("Embedded build identity source.base_commit must be 40 hex or null.")
    if not isinstance(source.get("dirty"), bool):
        raise Conflict("Embedded build identity source.dirty must be boolean.")
    if expected_version is not None and version != expected_version:
        raise Conflict("Embedded build identity version does not match the installed bridge.")
    if expected_target is not None and target != expected_target:
        raise Conflict("Embedded build identity target does not match the installed target.")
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


def embedded_bridge_manifest(data):
    """Return the build's complete bridge manifest digest, when present."""
    count = data.count(BRIDGE_MANIFEST_MARKER)
    if not count:
        return None
    start = data.index(BRIDGE_MANIFEST_MARKER) + len(BRIDGE_MANIFEST_MARKER)
    encoded = data[start:start + 65]
    if count != 1 or not re.fullmatch(rb"[a-f0-9]{64}\n", encoded):
        raise Conflict("Artifact-worker binary has an invalid or duplicate embedded bridge manifest.")
    return encoded[:-1].decode("ascii")


def _worker_manifest_paths(payload_dir, companion=None, manifest=None):
    payload = Path(payload_dir)
    roots = _worker_search_roots(payload)
    candidates = []
    if manifest:
        candidates.append(Path(manifest))
    if companion and companion != "auto":
        companion = Path(companion)
        candidates.extend((
            companion.parent / WORKER_MANIFEST_NAME,
            companion.parent.parent / WORKER_MANIFEST_NAME,
        ))
    candidates.extend((
        payload / WORKER_MANIFEST_NAME,
        payload.parent / WORKER_MANIFEST_NAME,
    ))
    seen = set()
    for candidate in candidates:
        absolute = Path(os.path.abspath(candidate.expanduser()))
        if absolute in seen:
            continue
        seen.add(absolute)
        try:
            root = _root_containing(absolute, roots)
        except Conflict:
            continue
        if os.path.lexists(absolute):
            return absolute, root
    return None


def _verify_worker_source(manifest_path, root, *, expected_version=None, companion=None,
                          expected_owner=None):
    manifest_path = Path(os.path.abspath(Path(manifest_path).expanduser()))
    try:
        manifest_data = _secure_read(manifest_path, root)
    except Conflict as error:
        raise Conflict(f"Artifact-worker manifest cannot be read securely: {error}") from error
    if companion and companion != "auto":
        explicit = Path(os.path.abspath(Path(companion).expanduser()))
        _assert_no_link_components(explicit, root)
    manifest = _json_object(manifest_data, "Artifact-worker manifest")
    if manifest.get("schema_version") != 1 or manifest.get("kind") != WORKER_MANIFEST_KIND:
        raise Conflict("Artifact-worker manifest has an unsupported schema/kind.")
    if manifest.get("worker_protocol") != WORKER_PROTOCOL:
        raise Conflict("Artifact-worker manifest protocol is not v1.")
    bridge_version = manifest.get("bridge_version")
    if not isinstance(bridge_version, str) or not VERSION_RE.fullmatch(bridge_version):
        raise Conflict("Artifact-worker manifest bridge_version is invalid.")
    if expected_version is not None and bridge_version != expected_version:
        raise Conflict("Artifact-worker manifest bridge_version does not match this package.")
    target = manifest.get("target")
    if target not in TARGETS:
        raise Conflict("Artifact-worker manifest target is invalid.")
    if target != _host_target():
        raise Conflict(
            f"Artifact-worker target {target!r} does not match this host {(_host_target() or 'unsupported')!r}.")
    relative = manifest.get("path")
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise Conflict("Artifact-worker manifest path must be a relative POSIX path.")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise Conflict("Artifact-worker manifest path escapes its manifest directory.")
    if path.name not in WORKER_EXECUTABLE_NAMES:
        raise Conflict("Artifact-worker manifest path does not name a supported worker executable.")
    binary = Path(os.path.abspath(manifest_path.parent / Path(*path.parts)))
    try:
        binary.relative_to(Path(os.path.abspath(root)))
    except ValueError as error:
        raise Conflict("Artifact-worker executable escapes its documented source root.") from error
    try:
        data = _secure_read(binary, root)
    except Conflict as error:
        raise Conflict(f"Artifact-worker executable cannot be read securely: {error}") from error
    if companion and companion != "auto":
        explicit = Path(os.path.abspath(Path(companion).expanduser()))
        if explicit != binary:
            raise Conflict("Artifact-worker manifest path does not match the requested companion.")
    if not isinstance(manifest.get("sha256"), str) or not SHA256_RE.fullmatch(manifest["sha256"]):
        raise Conflict("Artifact-worker manifest digest is invalid.")
    if sha256_bytes(data) != manifest["sha256"]:
        raise Conflict("Artifact-worker executable digest does not match its manifest.")
    if manifest.get("bytes") != len(data):
        raise Conflict("Artifact-worker executable size does not match its manifest.")
    if _binary_architecture(data) != _target_platform(target):
        raise Conflict("Artifact-worker executable architecture does not match its target.")
    if b"artifact-worker" not in data:
        raise Conflict("Artifact-worker executable does not advertise the artifact-worker command.")
    build = manifest.get("build")
    if not isinstance(build, dict) or build.get("version") != bridge_version:
        raise Conflict("Artifact-worker build version does not match bridge_version.")
    base_commit = build.get("source_commit")
    if base_commit is not None and (not isinstance(base_commit, str)
                                    or not re.fullmatch(r"[a-f0-9]{40}", base_commit)):
        raise Conflict("Artifact-worker build source_commit must be 40 hex or null.")
    if build.get("target", target) != target:
        raise Conflict("Artifact-worker build target does not match the manifest target.")
    embedded = extract_build_identity(data, expected_version=bridge_version, expected_target=target)
    if build.get("source") != embedded["source"] \
            or build.get("source_commit") != embedded["source"]["base_commit"]:
        raise Conflict("Artifact-worker manifest source identity does not match the binary.")
    owner = manifest.get("owner")
    if not isinstance(owner, dict) or owner.get("kind") not in {"package-archive", "mcp-reaper-install"}:
        raise Conflict("Artifact-worker manifest owner is invalid.")
    if owner.get("kind") == "mcp-reaper-install":
        if not isinstance(owner.get("install_id"), str) or not isinstance(owner.get("resource_identity"), str):
            raise Conflict("Installed artifact-worker manifest owner is incomplete.")
    if expected_owner is not None and owner.get("kind") != expected_owner:
        raise Conflict(
            f"Artifact-worker manifest owner {owner.get('kind')!r} does not match its {expected_owner!r} location.")
    return {
        "manifest": manifest,
        "manifest_path": manifest_path,
        "manifest_sha256": sha256_bytes(manifest_data),
        "binary": binary,
        "binary_data": data,
        "binary_sha256": manifest["sha256"],
        "binary_bytes": len(data),
        "bridge_version": bridge_version,
        "target": target,
        "protocol": WORKER_PROTOCOL,
        "build": {"version": bridge_version, "source_commit": base_commit,
                  "target": target, "source": embedded["source"]},
        "owner": owner,
    }


def _expected_owner_for_path(payload_dir, manifest_path):
    payload = Path(os.path.abspath(Path(payload_dir).expanduser()))
    manifest = Path(os.path.abspath(Path(manifest_path).expanduser()))
    if manifest == payload / WORKER_MANIFEST_NAME:
        return "mcp-reaper-install"
    if manifest == payload.parent / WORKER_MANIFEST_NAME:
        return "package-archive"
    raise Conflict("Artifact-worker manifest is not in a documented installed or archive location.")


def _adjacent_worker(payload_dir, version, bridge_digest):
    found = _worker_manifest_paths(payload_dir)
    if found is None:
        return {"state": "not_provisioned",
                "reason": "No archived artifact-worker.json is adjacent to the bridge payload."}
    manifest, root = found
    try:
        verified = _verify_worker_source(
            manifest, root, expected_version=version, expected_owner="package-archive")
        _verify_bridge_pair(verified, bridge_digest)
    except Conflict as error:
        return {"state": "blocked", "reason": str(error), "manifest": str(manifest)}
    return {
        "state": "verified_adjacent",
        "installed": False,
        "manifest": str(manifest),
        "manifest_sha256": verified["manifest_sha256"],
        "binary_sha256": verified["binary_sha256"],
        "target": verified["target"],
        "protocol": verified["protocol"],
        "bridge_version": verified["bridge_version"],
        "build": verified["build"],
    }


def validate_worker_receipt(receipt, *, expected_install_id=None,
                            expected_resource_identity=None,
                            expected_manifest_sha256=None,
                            expected_executable_sha256=None,
                            expected_target=None,
                            expected_bridge_version=None):
    """Validate the private receipt W binds installed manifest/binary to."""
    required = {
        "schema_version", "kind", "install_id", "resource_identity", "bridge_version",
        "worker_protocol", "target", "manifest_path", "manifest_sha256",
        "executable_path", "executable_sha256", "build", "owner",
    }
    if not isinstance(receipt, dict) or set(receipt) != required:
        raise Conflict("Artifact-worker receipt fields are invalid.")
    if type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1 \
            or receipt["kind"] != "mcp-reaper-artifact-worker-receipt":
        raise Conflict("Artifact-worker receipt has an unsupported schema/kind.")
    if not isinstance(receipt.get("install_id"), str) or not INSTALL_ID_RE.fullmatch(receipt["install_id"]):
        raise Conflict("Artifact-worker receipt install_id is invalid.")
    if not isinstance(receipt.get("resource_identity"), str) or not SHA256_RE.fullmatch(
            receipt["resource_identity"]):
        raise Conflict("Artifact-worker receipt resource_identity is invalid.")
    if not isinstance(receipt.get("bridge_version"), str) or not VERSION_RE.fullmatch(
            receipt["bridge_version"]):
        raise Conflict("Artifact-worker receipt bridge_version is invalid.")
    if type(receipt["worker_protocol"]) is not int or receipt["worker_protocol"] != WORKER_PROTOCOL:
        raise Conflict("Artifact-worker receipt protocol is not v1.")
    if receipt.get("target") not in TARGETS:
        raise Conflict("Artifact-worker receipt target is invalid.")
    if receipt.get("manifest_path") != WORKER_MANIFEST_RELATIVE:
        raise Conflict("Artifact-worker receipt manifest_path is not the canonical installed path.")
    if receipt.get("executable_path") != _worker_binary_relative(receipt["target"]):
        raise Conflict("Artifact-worker receipt executable_path is invalid.")
    for field in ("manifest_sha256", "executable_sha256"):
        if not isinstance(receipt.get(field), str) or not SHA256_RE.fullmatch(receipt[field]):
            raise Conflict(f"Artifact-worker receipt {field} is invalid.")
    build = receipt.get("build")
    if not isinstance(build, dict) or set(build) != {"version", "source_commit", "target", "source"}:
        raise Conflict("Artifact-worker receipt build record is invalid.")
    source = build.get("source")
    if not isinstance(source, dict) or set(source) != {"kind", "sha256", "base_commit", "dirty"}:
        raise Conflict("Artifact-worker receipt build source identity is invalid.")
    base_commit = build.get("source_commit")
    if build.get("version") != receipt["bridge_version"] or build.get("target") != receipt["target"] \
            or (base_commit is not None and (not isinstance(base_commit, str)
                                             or not re.fullmatch(r"[a-f0-9]{40}", base_commit))) \
            or source.get("base_commit") != base_commit \
            or source.get("kind") != BUILD_IDENTITY_KIND \
            or not isinstance(source.get("sha256"), str) or not SHA256_RE.fullmatch(source["sha256"]) \
            or not isinstance(source.get("dirty"), bool):
        raise Conflict("Artifact-worker receipt build does not match its binding.")
    owner = receipt.get("owner")
    if not isinstance(owner, dict) or set(owner) != {"kind", "install_id", "resource_identity"} \
            or owner.get("kind") != "mcp-reaper-install" \
            or owner.get("install_id") != receipt["install_id"] \
            or owner.get("resource_identity") != receipt["resource_identity"]:
        raise Conflict("Artifact-worker receipt owner is not bound to this installation.")
    if expected_install_id is not None and receipt["install_id"] != expected_install_id:
        raise Conflict("Artifact-worker receipt does not belong to the expected installation ID.")
    if expected_resource_identity is not None \
            and receipt["resource_identity"] != expected_resource_identity:
        raise Conflict("Artifact-worker receipt does not belong to the expected resource identity.")
    if expected_manifest_sha256 is not None \
            and receipt["manifest_sha256"] != expected_manifest_sha256:
        raise Conflict("Artifact-worker receipt manifest digest does not match the installed manifest.")
    if expected_executable_sha256 is not None \
            and receipt["executable_sha256"] != expected_executable_sha256:
        raise Conflict("Artifact-worker receipt executable digest does not match the installed binary.")
    if expected_target is not None and receipt["target"] != expected_target:
        raise Conflict("Artifact-worker receipt target does not match the installed binary.")
    if expected_bridge_version is not None \
            and receipt["bridge_version"] != expected_bridge_version:
        raise Conflict("Artifact-worker receipt bridge version does not match the installed bridge.")
    return receipt


def validate_main_receipt_records(resource_dir):
    resource = Path(os.path.realpath(resource_dir))
    main = _parse_receipt(_resource_file(resource, MAIN_RECEIPT)[0])
    if main is None:
        raise Conflict("Main install receipt is missing.")
    _check_receipt_identity(main, resource_identity(resource))
    for record in main["owned_files"]:
        data, _ = _resource_file(resource, record["path"])
        if data is None or sha256_bytes(data) != record["sha256"]:
            raise Conflict(
                f"Main install receipt owned file digest does not match: {record['path']}")
    return main


def validate_worker_against_main(resource_dir):
    """Bind an installed worker receipt to the actual main installation and binary."""
    resource = Path(os.path.realpath(resource_dir))
    main = validate_main_receipt_records(resource)
    worker = _parse_receipt(_resource_file(resource, WORKER_RECEIPT)[0], worker=True)
    if worker is None:
        raise Conflict("Both a main install receipt and an artifact-worker receipt are required.")
    identity = resource_identity(resource)
    _check_receipt_identity(worker, identity, main["install_id"])
    _validate_installed_pair(
        main, worker, _resource_file(resource, WORKER_MANIFEST_RELATIVE, private=os.name == "nt"),
        _resource_file(resource, worker["executable_path"], private=os.name == "nt"))
    return {"main": main, "worker": worker, "identity": identity}


def _validate_installed_pair(main, worker, manifest_file, executable_file):
    if main is None or main.get("source") != _main_source_from_worker(worker) \
            or main["package_version"] != worker["bridge_version"]:
        raise Conflict("Main install receipt source binding does not match the worker receipt.")
    manifest_data, manifest_mode = manifest_file
    executable_data, executable_mode = executable_file
    if manifest_data is None or sha256_bytes(manifest_data) != worker["manifest_sha256"] \
            or manifest_mode not in {None, 0o600}:
        raise Conflict("Installed worker manifest digest does not match its receipt.")
    if executable_data is None or sha256_bytes(executable_data) != worker["executable_sha256"] \
            or executable_mode not in {None, 0o700}:
        raise Conflict("Installed worker executable digest/mode does not match its receipt.")
    if worker["target"] != _host_target():
        raise Conflict("Installed worker receipt target does not match this host.")
    if _binary_architecture(executable_data) != _target_platform(worker["target"]) \
            or b"artifact-worker" not in executable_data:
        raise Conflict("Installed worker architecture does not match its receipt target.")
    embedded = extract_build_identity(
        executable_data, expected_version=worker["bridge_version"],
        expected_target=worker["target"])
    if worker["build"].get("source") != embedded["source"] \
            or worker["build"].get("source_commit") != embedded["source"]["base_commit"]:
        raise Conflict("Installed worker build identity does not match the actual binary.")
    manifest = _json_object(manifest_data, "Installed worker manifest")
    bridge_digest = embedded_bridge_manifest(executable_data)
    expected = _installed_worker_manifest(
        worker, install_id=main["install_id"], identity=main["resource_identity"],
        bridge_digest=main["manifest_sha256"], binary_size=len(executable_data))
    if bridge_digest == main["manifest_sha256"] and "bridge_manifest_sha256" not in manifest:
        # A binary that proves the manifest itself does not need the legacy
        # private-source proof serialized in the installed worker manifest.
        expected.pop("bridge_manifest_sha256")
    if manifest != expected or bridge_digest not in (None, main["manifest_sha256"]):
        raise Conflict("Installed worker manifest is not bound to the complete bridge manifest.")


def _worker_binary_relative(target):
    executable = "mcp-reaper.exe" if "windows" in target else "mcp-reaper"
    return f"{WORKER_BIN_DIR}/{executable}"


def _installed_worker_manifest(worker, *, install_id, identity, bridge_digest, binary_size):
    return {
        "schema_version": 1,
        "kind": WORKER_MANIFEST_KIND,
        "worker_protocol": WORKER_PROTOCOL,
        "bridge_version": worker["bridge_version"],
        "target": worker["target"],
        "path": "bin/" + PurePosixPath(worker["executable_path"]).name,
        "bytes": binary_size,
        "sha256": worker["executable_sha256"],
        "bridge_manifest_sha256": bridge_digest,
        "build": worker["build"],
        "owner": {
            "kind": "mcp-reaper-install",
            "install_id": install_id,
            "resource_identity": identity,
        },
    }


def _verify_bridge_pair(verified, bridge_digest, *, installed_resource=None):
    proved_digest = embedded_bridge_manifest(verified["binary_data"])
    if proved_digest == bridge_digest:
        return
    if proved_digest is None and installed_resource is not None \
            and verified["owner"]["kind"] == "mcp-reaper-install":
        binding = validate_worker_against_main(installed_resource)
        if binding["main"]["manifest_sha256"] == bridge_digest \
                and binding["worker"]["manifest_sha256"] == verified["manifest_sha256"] \
                and binding["worker"]["executable_sha256"] == verified["binary_sha256"]:
            return
    if proved_digest is None:
        raise Conflict("Artifact worker has no authenticated complete bridge manifest.")
    raise Conflict("Artifact-worker binary does not match the complete bridge manifest.")


def _verified_worker_from_binary(executable, *, target, version, source_commit_value=None,
                                  expected_source_sha256=None):
    executable = Path(os.path.abspath(Path(executable).expanduser()))
    if executable.is_symlink() or not executable.is_file():
        raise Conflict("Provisioned artifact-worker executable must be a regular non-link file.")
    if target not in TARGETS or target != _host_target():
        raise Conflict("Provisioned artifact-worker target does not match this host.")
    if not VERSION_RE.fullmatch(version or ""):
        raise Conflict("Provisioned artifact-worker bridge version is invalid.")
    if source_commit_value is not None and not re.fullmatch(r"[a-f0-9]{40}", source_commit_value):
        raise Conflict("Provisioned artifact-worker source commit must be 40 lowercase hex or null.")
    data = _secure_read(executable, executable.parent)
    if _binary_architecture(data) != _target_platform(target):
        raise Conflict("Provisioned artifact-worker architecture does not match its target.")
    if b"artifact-worker" not in data:
        raise Conflict("Provisioned executable does not advertise artifact-worker.")
    identity = extract_build_identity(data, expected_version=version, expected_target=target)
    if source_commit_value is not None \
            and identity["source"]["base_commit"] != source_commit_value:
        raise Conflict("Caller source commit does not match the embedded build identity base commit.")
    if expected_source_sha256 is not None \
            and identity["source"]["sha256"] != expected_source_sha256:
        raise Conflict("Caller expected source identity does not match the embedded build identity.")
    build = {
        "version": version,
        "source_commit": identity["source"]["base_commit"],
        "target": target,
        "source": identity["source"],
    }
    return {
        "manifest": None,
        "manifest_path": None,
        "manifest_sha256": None,
        "binary": executable,
        "binary_data": data,
        "binary_sha256": sha256_bytes(data),
        "binary_bytes": len(data),
        "bridge_version": version,
        "target": target,
        "protocol": WORKER_PROTOCOL,
        "build": build,
        "owner": {"kind": "package-archive", "name": PACKAGE_NAME},
    }


def _source_root_for_bridge(bridge_dir, source_root=None):
    bridge = Path(os.path.abspath(Path(bridge_dir).expanduser()))
    if source_root is not None:
        root = Path(os.path.abspath(Path(source_root).expanduser()))
    else:
        try:
            result = subprocess.run(
                ["git", "-C", str(bridge), "rev-parse", "--show-toplevel"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
        except OSError as error:
            raise MissingPrerequisite(f"Git is unavailable to authenticate the source root: {error}") from error
        if result.returncode != 0:
            raise MissingPrerequisite(
                "The bridge source root is not an exact Git worktree; "
                "pass --source-root with the exact root/bridge directory.")
        try:
            root = Path(os.path.abspath(result.stdout.decode("utf-8").strip()))
        except (UnicodeDecodeError, OSError) as error:
            raise Conflict(f"Git source root is not a readable UTF-8 path: {error}") from error
    expected = Path(os.path.normpath(root / "bridge"))
    if Path(os.path.normpath(bridge)) != expected:
        raise Conflict("The authenticated source directory must be exactly <source_root>/bridge.")
    _assert_no_link_components(bridge, root)
    try:
        root = root.resolve(strict=True)
    except OSError as error:
        raise Conflict(f"Source root is not a readable directory: {error}") from error
    if not bridge.is_dir():
        raise Conflict("The authenticated bridge directory is missing.")
    return root


def _snapshot_bridge_lua(bridge_dir):
    snapshot = source_provenance.snapshot_files(bridge_dir)
    return {name: record for name, record in snapshot.items() if name.endswith(".lua")}


def provision_private_worker(resource_dir, bridge_dir, executable, *, target=None,
                             version=None, source_commit_value=None, expected_source_sha256=None,
                             source_root=None, source_manifest=None, install_id=None):
    """Provision Lua + a matched target binary into a caller-owned resource.

    This is the importable test/native-harness helper. It writes only below the
    supplied resource directory and returns the installed source-directory
    pointer. It never writes into the repository or a user-global location.
    """
    resource = Path(resource_dir)
    if not resource.is_dir():
        raise MissingPrerequisite(f"REAPER resource directory does not exist: {resource}")
    bridge_dir = Path(bridge_dir)
    target = target or _host_target()
    version = version or "0.0.0-local"
    initial = _verified_worker_from_binary(
        executable, target=target, version=version, source_commit_value=source_commit_value,
        expected_source_sha256=expected_source_sha256)
    embedded_source = initial["build"]["source"]
    if source_manifest is not None:
        raise Conflict(
            "A caller-supplied source manifest is not a trust anchor for private provisioning; "
            "use the exact Git source root and its normative V2 digest.")
    source_root_path = _source_root_for_bridge(bridge_dir, source_root)
    snapshot = _snapshot_bridge_lua(bridge_dir)
    try:
        computed_source = source_provenance.canonical_source_digest(source_root_path)
        included_paths = source_provenance.source_paths(source_root_path)
    except source_provenance.ProvenanceError as error:
        raise Conflict(f"Cannot compute the normative source identity: {error}") from error
    bridge_resolved = Path(bridge_dir).resolve(strict=True)
    for name in snapshot:
        relative = (bridge_resolved / name).relative_to(source_root_path).as_posix()
        if relative not in included_paths:
            raise Conflict(
                f"Copied bridge Lua is not part of the canonical source set: {relative}")
    if computed_source != embedded_source["sha256"]:
        raise Conflict(
            "Copied bridge source root does not match the selected binary's embedded source identity.")
    if expected_source_sha256 is not None and expected_source_sha256 != computed_source:
        raise Conflict("Caller expected source identity does not match the computed source root.")
    verified = _verified_worker_from_binary(
        executable, target=target, version=version, source_commit_value=source_commit_value,
        expected_source_sha256=computed_source)
    records, version, bridge_digest = _load_payload(bridge_dir, version=version)
    if _snapshot_bridge_lua(bridge_dir) != snapshot:
        raise Conflict("Bridge source bytes/modes changed during worker provisioning.")
    if {record["source"].name: record["sha256"] for record in records} != {
            name: info["sha256"] for name, info in snapshot.items()}:
        raise Conflict("Staged bridge Lua does not match the verified source snapshot.")
    try:
        final_source = source_provenance.canonical_source_digest(source_root_path)
    except source_provenance.ProvenanceError as error:
        raise Conflict(f"Cannot recheck the normative source identity: {error}") from error
    if final_source != computed_source:
        raise Conflict("Source root changed during worker provisioning.")
    if embedded_bridge_manifest(verified["binary_data"]) not in (None, bridge_digest):
        raise Conflict("Embedded bridge manifest does not match the authenticated source root.")
    resource = _canonical_resource(resource)
    installed = _install_generation(
        resource, records, version, bridge_digest, install_id=install_id,
        verified_worker=verified, require_companion=True)
    source_directory = _safe_join(resource, PAYLOAD_ROOT, directory=True)
    return {
        "ok": True,
        "action": "provision-worker",
        "install_id": installed["install_id"],
        "resource_identity": installed["resource_identity"],
        "resource_path": str(resource),
        "source_directory": str(source_directory),
        "source_directory_relative": PAYLOAD_ROOT,
        "source_root": str(source_root_path),
        "source_sha256": computed_source,
        "bridge_version": version,
        "target": target,
        "companion": installed["companion"],
        "manifest": str(source_directory / WORKER_MANIFEST_NAME),
        "receipt": str(_destination(resource, WORKER_RECEIPT)),
    }


def _new_worker(verified, main):
    receipt = {
        "schema_version": 1,
        "kind": "mcp-reaper-artifact-worker-receipt",
        "install_id": main["install_id"],
        "resource_identity": main["resource_identity"],
        "bridge_version": verified["bridge_version"],
        "worker_protocol": WORKER_PROTOCOL,
        "target": verified["target"],
        "manifest_path": WORKER_MANIFEST_RELATIVE,
        "executable_path": _worker_binary_relative(verified["target"]),
        "executable_sha256": verified["binary_sha256"],
        "build": verified["build"],
    }
    manifest = _installed_worker_manifest(
        receipt, install_id=main["install_id"], identity=main["resource_identity"],
        bridge_digest=main["manifest_sha256"], binary_size=verified["binary_bytes"])
    manifest_bytes = _json_bytes(manifest)
    receipt.update(manifest_sha256=sha256_bytes(manifest_bytes), owner=manifest["owner"])
    return validate_worker_receipt(receipt), {
        receipt["executable_path"]: (verified["binary_data"], _write_mode(0o700)),
        WORKER_MANIFEST_RELATIVE: (manifest_bytes, _write_mode(0o600)),
    }


def _worker_report(receipt, state):
    return {
        "state": state,
        "manifest": receipt["manifest_path"],
        "executable": receipt["executable_path"],
        "manifest_sha256": receipt["manifest_sha256"],
        "executable_sha256": receipt["executable_sha256"],
        "target": receipt["target"],
        "protocol": WORKER_PROTOCOL,
        "bridge_version": receipt["bridge_version"],
        "build": receipt["build"],
    }


def _main_source_from_worker(worker):
    return {
        "schema_version": 1,
        "kind": "artifact-worker",
        "bridge_version": worker["bridge_version"],
        "worker_protocol": worker["worker_protocol"],
        "target": worker["target"],
        "manifest_sha256": worker["manifest_sha256"],
        "executable_sha256": worker["executable_sha256"],
        "build": worker["build"],
    }


def _check_receipt_identity(receipt, identity, install_id=None):
    if receipt is not None:
        if receipt["resource_identity"] != identity:
            raise Conflict("The receipt belongs to a different canonical resource directory.")
        if install_id is not None and receipt["install_id"] != install_id:
            raise Conflict("A different install_id already owns this resource directory.")


def _payload_bridge_version(records):
    for record in records:
        if record["destination"] == f"{PAYLOAD_ROOT}/mcp_reaper_runtime_store.lua":
            match = re.search(rb'(?m)^store\.bridge_version[ \t]*=[ \t]*"([^"\r\n]+)"[ \t]*\r?$',
                              record["data"])
            return match[1].decode("utf-8") if match else None
    return None


def _load_payload(payload_dir, manifest_path=None, version=None):
    payload = Path(os.path.abspath(payload_dir))
    if not payload.is_dir():
        raise MissingPrerequisite(f"Payload directory does not exist: {payload}")
    manifest = None
    if manifest_path:
        path = Path(os.path.abspath(manifest_path))
        manifest = _json_object(_secure_read(path, path.parent), "Package manifest")
    records = []
    if manifest is not None:
        version = version or manifest.get("version")
        entries = manifest.get("bridge_files")
        if not isinstance(entries, list) or not entries:
            raise Conflict("Package manifest has no bridge_files entries.")
        seen_destinations = set()
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise Conflict(f"Manifest bridge_files[{index}] is not an object.")
            source = entry.get("source")
            source_path = source.get("path") if isinstance(source, dict) else None
            path = payload / _validate_relative(source_path)
            data = _secure_read(path, payload)
            if "sha256" in source and sha256_bytes(data) != source["sha256"]:
                raise Conflict(f"Manifest digest does not match payload file: {path}")
            if "bytes" in source and len(data) != source["bytes"]:
                raise Conflict(f"Manifest byte count does not match payload file: {path}")
            destination = entry.get("destination", f"{PAYLOAD_ROOT}/{path.name}")
            _validate_relative(destination, DESTINATION_RE)
            if Path(destination).name != path.name:
                raise Conflict("Payload files must keep their validated file name.")
            if destination.casefold() in seen_destinations:
                raise Conflict(f"Duplicate or case-folded package destination: {destination}")
            seen_destinations.add(destination.casefold())
            role = entry.get("role")
            if role not in {"bridge_entry", "bridge_module", "documentation"}:
                raise Conflict("Package manifest has an invalid file role.")
            if path.suffix != ".lua":
                raise Conflict(f"Bridge payload file is not Lua: {path}")
            records.append({"destination": destination, "source": path, "data": data,
                            "sha256": sha256_bytes(data), "kind": role})
    else:
        names = {}
        folded = {}
        for path in sorted(payload.rglob("*.lua")):
            if path.is_symlink():
                raise Conflict(f"Payload sources must not be symbolic links: {path}")
            if not path.is_file() or path.parent != payload:
                raise Conflict("Bridge payload must contain flat Lua modules beside the entry point.")
            name = path.name
            if not FILE_RE.fullmatch(name):
                raise Conflict(f"Unsafe bridge module name: {name!r}")
            key = name.casefold()
            if key in folded:
                raise Conflict(f"Payload names collide after case folding: {folded[key]!r} and {name!r}")
            folded[key] = name
            names[name] = path
        if ENTRY not in names:
            raise Conflict(f"Bridge entry {ENTRY!r} is missing from the payload.")
        for name in sorted(names):
            data = _secure_read(names[name], payload)
            records.append({"destination": f"{PAYLOAD_ROOT}/{name}", "source": names[name],
                            "data": data, "sha256": sha256_bytes(data),
                            "kind": "bridge_entry" if name == ENTRY else "bridge_module"})
    if not any(record["kind"] == "bridge_entry" for record in records):
        raise Conflict("Payload has no bridge_entry file.")
    if not any(record["kind"] == "bridge_module" for record in records):
        raise Conflict("Payload has no bridge_module files.")
    names = {record["source"].name for record in records}
    unlisted = sorted(path.name for path in payload.glob("*.lua") if path.name not in names)
    if unlisted and manifest is not None:
        raise Conflict(f"Payload contains modules omitted from the manifest: {unlisted}")
    reference_re = re.compile(r"[\"']([A-Za-z0-9_.-]+\.lua)[\"']")
    for record in records:
        try:
            text = record["data"].decode("utf-8")
        except UnicodeDecodeError as error:
            raise Conflict(f"Payload module is not valid UTF-8: {record['destination']}") from error
        referenced = set(reference_re.findall(text))
        missing = sorted(referenced - names)
        if missing:
            raise Conflict(
                f"{record['destination']} references modules missing from the payload: {missing}")
    version = version or _payload_bridge_version(records) or "0.0.0-local"
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise Conflict(f"Invalid package version: {version!r}")
    digest = manifest_digest(version, records)
    return records, version, digest


def _new_receipt(*, install_id, version, identity, bridge_digest, records, startup):
    owned = [
        {"path": record["destination"], "sha256": record["sha256"], "kind": record["kind"]}
        for record in sorted(records, key=lambda item: item["destination"])
    ]
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "install_id": install_id,
        "package_version": version,
        "resource_identity": identity,
        "manifest_sha256": bridge_digest,
        "owned_files": owned,
        "startup": startup,
    }
    return validate_receipt(receipt)


def _transaction_root(resource):
    private = _contained_path(resource, (TRANSACTION_RELATIVE[0],), directory=True)
    if private.exists():
        # Older installers created this parent as 0755. Receipts and the
        # transaction subtree must still be private.
        _check_private(private.lstat(), private, directory=True, allowed_permissions=0o055)
    root = _contained_path(resource, TRANSACTION_RELATIVE, directory=True)
    if root.exists():
        _check_private(root.lstat(), root, directory=True)
    return root


def _pending_directories(resource):
    root = _transaction_root(resource)
    pending = []
    if root.exists():
        with _directory_handle(resource, TRANSACTION_RELATIVE):
            for directory in sorted(root.iterdir()):
                info = _metadata(directory)
                if info is None:
                    raise Conflict(f"Transaction directory changed during inspection: {directory}")
                _check_private(info, directory, directory=True)
                if not TRANSACTION_ID_RE.fullmatch(directory.name):
                    raise Conflict(f"Unrecognized transaction directory: {directory}")
                pending.append(directory)
    if len(pending) > 1:
        raise Conflict("Multiple transactions claim this resource; refusing to choose a generation.")
    return pending


def _stage_name(destination):
    return sha256_bytes(("stage:" + destination).encode("utf-8"))


def _check_transaction_paths(resource, destinations=()):
    if os.name != "nt":
        return
    # These are ordinary Win32/REAPER resource paths. Require the complete
    # generation to fit even on Windows hosts without long-path opt-in.
    sample_id = "0" * 32
    paths = [
        resource.joinpath(*TRANSACTION_RELATIVE, sample_id, "staging", "0" * 64),
        resource / TRANSACTION_RELATIVE[0] / f".prepare-{sample_id}" / "staging" / ("0" * 64),
    ]
    paths.extend(resource / relative for relative in destinations)
    if any(len(str(path).encode("utf-16-le")) // 2 >= 260 for path in paths):
        raise MissingPrerequisite(
            "The Windows resource path is too long for a complete installer transaction (MAX_PATH).")


def _write_mode(mode):
    return mode if os.name != "nt" else None


def _fingerprint(file):
    data, mode = file
    return None if data is None else {"sha256": sha256_bytes(data), "mode": mode}


def _validate_fingerprint(value):
    if value is not None and (not isinstance(value, dict) or set(value) != {"sha256", "mode"}
                              or not _valid_digest(value["sha256"]) or not _valid_mode(value["mode"])):
        raise Conflict("Transaction contains an invalid file preimage or target.")


def _valid_mode(mode):
    if os.name == "nt":
        return mode is None
    return type(mode) is int and 0 <= mode <= 0o7777


def _receipt_image(file):
    data, mode = file
    return None if data is None else {"data": data.decode("utf-8"), "mode": mode}


def _receipt_file(image):
    if image is None:
        return None, None
    if not isinstance(image, dict) or set(image) != {"data", "mode"} \
            or not isinstance(image["data"], str) or not _valid_mode(image["mode"]) \
            or (image["mode"] is not None and image["mode"] & 0o077):
        raise Conflict("Transaction contains an invalid private receipt image.")
    return _utf8(image["data"]), image["mode"]


def _utf8(text):
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise Conflict("Transaction contains an invalid UTF-8 preimage.") from error


def _owned_files(main, worker):
    files = {record["path"]: record["sha256"] for record in main["owned_files"]} if main else {}
    if worker:
        files.update({worker["manifest_path"]: worker["manifest_sha256"],
                      worker["executable_path"]: worker["executable_sha256"]})
    return files


def _startup_transition(resource, mode, install_id, before_main, current):
    data, mode_bits = current
    snapshot = StartupSnapshot(data is not None, data)
    prior = before_main["startup"] if before_main else None
    if mode == "uninstall":
        if prior["state"] not in MANAGED_STARTUP or (not snapshot.encoding_error and snapshot.block is None):
            return current, None
        startup_mode = "disable"
    else:
        startup_mode = mode
    target, receipt, _ = _plan_startup(
        snapshot, startup_mode, install_id=install_id,
        entry_path=_safe_join(resource, f"{PAYLOAD_ROOT}/{ENTRY}"), prior=prior)
    target_mode = None if target is None else mode_bits if data is not None else _write_mode(0o600)
    return (target, target_mode), receipt


def _read_stages(resource, directory, expected):
    with _directory_handle(resource, directory.relative_to(resource).parts):
        inventory = {entry.name: entry for entry in directory.iterdir()}
        if set(inventory) - {"staging", "transaction.json", "apply"} or "staging" not in inventory:
            raise Conflict(f"Unrecognized transaction contents: {directory}")
        if "apply" in inventory:
            scratch = inventory["apply"]
            _check_private(_metadata(scratch), scratch, allowed_permissions=0o077)
        staging = inventory["staging"]
        _check_private(_metadata(staging), staging, directory=True)
        with _directory_handle(resource, staging.relative_to(resource).parts):
            if {entry.name for entry in staging.iterdir()} != expected:
                raise Conflict("Transaction staging inventory does not match the derived stage names.")
            contents = {}
            for name in sorted(expected):
                data, _ = _read_file(staging / name, resource, private=True)
                if data is None:
                    raise Conflict(f"Transaction stage disappeared: {name}")
                contents[name] = data
            return contents


def _transaction_steps(resource, journal, transaction_id, stage_reader, *, fresh=False):
    fields = {"schema_version", "kind", "transaction_id", "resource_identity", "install_id",
              "main", "worker", "files", "startup_mode", "startup_preimage"}
    if set(journal) != fields or type(journal["schema_version"]) is not int \
            or journal["schema_version"] != TRANSACTION_SCHEMA_VERSION \
            or journal["kind"] != "mcp-reaper-transaction":
        raise Conflict("Unsupported transaction journal; preserving it without replay.")
    identity = resource_identity(resource)
    install_id = journal["install_id"]
    if journal["transaction_id"] != transaction_id or journal["resource_identity"] != identity \
            or not isinstance(install_id, str) or not INSTALL_ID_RE.fullmatch(install_id):
        raise Conflict("Transaction identity does not match this resource directory or installation.")

    receipt_files = {}
    parsed = {}
    for kind in ("main", "worker"):
        images = journal[kind]
        if not isinstance(images, dict) or set(images) != {"before", "after"}:
            raise Conflict("Transaction is missing receipt preimage or target.")
        files = [_receipt_file(images[phase]) for phase in ("before", "after")]
        receipts = [_parse_receipt(file[0], worker=(kind == "worker")) for file in files]
        for receipt in receipts:
            _check_receipt_identity(receipt, identity, install_id)
        receipt_files[kind] = files
        parsed[kind] = receipts
    before_main, after_main = parsed["main"]
    before_worker, after_worker = parsed["worker"]
    mode = journal["startup_mode"]
    if mode not in ("enable", "disable", "preserve", "uninstall") \
            or (after_main is None) != (mode == "uninstall") \
            or (mode == "uninstall" and before_main is None) \
            or bool(after_main and "source" in after_main) != (after_worker is not None):
        raise Conflict("Transaction contains inconsistent target receipts or startup mode.")

    before_owned = _owned_files(before_main, before_worker)
    after_owned = _owned_files(after_main, after_worker)
    files = journal["files"]
    expected_paths = before_owned.keys() | after_owned.keys() | {STARTUP_RELATIVE}
    if not isinstance(files, dict) or set(files) != expected_paths \
            or len({relative.casefold() for relative in expected_paths}) != len(expected_paths):
        raise Conflict("Transaction destinations do not match the exact owned paths.")
    _check_transaction_paths(resource, expected_paths)
    expected_stages = set()
    for relative, record in files.items():
        if not isinstance(record, dict) or set(record) != {"before", "after", "stage"}:
            raise Conflict(f"Invalid transaction record: {relative}")
        before, after = record["before"], record["after"]
        _validate_fingerprint(before)
        _validate_fingerprint(after)
        stage = _stage_name(relative) if after is not None and after != before else None
        if record["stage"] != stage:
            raise Conflict(f"Transaction has an invalid derived stage name: {relative}")
        if stage is not None:
            expected_stages.add(stage)
        if relative in after_owned:
            if after is None or after["sha256"] != after_owned[relative]:
                raise Conflict(f"Transaction target disagrees with its receipt: {relative}")
        elif relative in before_owned:
            allow_remove = before is not None and before["sha256"] == before_owned[relative]
            if after != (None if allow_remove else before):
                raise Conflict(f"Transaction would remove or replace a modified retired file: {relative}")

    stages = stage_reader(expected_stages)
    if stages.keys() != expected_stages:
        raise Conflict("Transaction stages do not match the derived stage names.")
    current_files = {relative: _resource_file(resource, relative) for relative in (
        *sorted(files), WORKER_RECEIPT, MAIN_RECEIPT)}
    before_states = {relative: record["before"] for relative, record in files.items()}
    after_files = {}
    for relative, record in files.items():
        after = record["after"]
        if record["stage"] is not None:
            after_file = stages[record["stage"]], after["mode"]
        else:
            after_file = (None, None) if after is None else current_files[relative]
        if _fingerprint(after_file) != after:
            raise Conflict(f"Recovery stopped: staged or unchanged bytes do not match: {relative}")
        after_files[relative] = after_file

    startup_before_state = before_states[STARTUP_RELATIVE]
    startup_after = after_files[STARTUP_RELATIVE]
    startup_text = journal["startup_preimage"]
    if startup_before_state == files[STARTUP_RELATIVE]["after"]:
        if startup_text is not None:
            raise Conflict("Unchanged startup unexpectedly has a recorded preimage.")
        startup_before = startup_after
    elif startup_before_state is None:
        if startup_text is not None:
            raise Conflict("Absent startup unexpectedly has a recorded preimage.")
        startup_before = None, None
    else:
        if not isinstance(startup_text, str):
            raise Conflict("Transaction is missing the startup preimage.")
        startup_before = _utf8(startup_text), startup_before_state["mode"]
    if _fingerprint(startup_before) != startup_before_state:
        raise Conflict("Transaction startup preimage does not match its digest.")
    expected_startup, expected_receipt = _startup_transition(resource, mode, install_id, before_main, startup_before)
    if expected_startup != startup_after or (after_main and expected_receipt != after_main["startup"]):
        raise Conflict("Transaction startup change is not bound to the receipt and preimage.")
    if after_worker:
        _validate_installed_pair(after_main, after_worker, after_files[WORKER_MANIFEST_RELATIVE],
                                 after_files[after_worker["executable_path"]])
        _check_worker_inputs(resource, files, current_files, after_files, receipt_files, after_worker, after_owned)

    # Validate that the whole resource lies at one prefix of the replay,
    # including both receipt images. Individually matching a preimage or
    # target is insufficient when a later boundary was reached first.
    current_states = {relative: _fingerprint(file) for relative, file in current_files.items()}
    before_states[MAIN_RECEIPT] = _fingerprint(receipt_files["main"][0])
    before_states[WORKER_RECEIPT] = _fingerprint(receipt_files["worker"][0])
    after_files[MAIN_RECEIPT] = receipt_files["main"][1]
    after_files[WORKER_RECEIPT] = receipt_files["worker"][1]
    order = sorted(relative for relative in files if DESTINATION_RE.fullmatch(relative))
    order.extend(sorted(relative for relative in files if relative.startswith(WORKER_BIN_DIR + "/")))
    if WORKER_MANIFEST_RELATIVE in files:
        order.append(WORKER_MANIFEST_RELATIVE)
    order.extend((WORKER_RECEIPT, STARTUP_RELATIVE, MAIN_RECEIPT))
    if mode == "uninstall":
        order.remove(STARTUP_RELATIVE)
        order.insert(0, STARTUP_RELATIVE)
    if all(before_states[relative] == _fingerprint(after_files[relative]) for relative in order):
        if current_states != before_states:
            raise Conflict("The installation changed during transaction planning.")
        return []

    steps = []
    expected_states = before_states.copy()
    def append(relative, target):
        previous = expected_states[relative]
        final = _fingerprint(target)
        if final != previous:
            steps.append((relative, previous, target, final))
            expected_states[relative] = final

    if before_main and "source" in before_main:
        disabled = {key: value for key, value in before_main.items() if key != "source"}
        append(MAIN_RECEIPT, (_json_bytes(disabled), _write_mode(0o600)))
    for relative in order:
        append(relative, after_files[relative])

    disagreements = {relative for relative, value in before_states.items()
                     if current_states[relative] != value}
    if fresh and disagreements:
        raise Conflict("The installation changed during transaction planning.")
    applied = None if disagreements else 0
    for index, (relative, _, _, final) in enumerate(steps, 1):
        if current_states[relative] == final:
            disagreements.discard(relative)
        else:
            disagreements.add(relative)
        if not disagreements:
            applied = index
    if applied is None:
        raise Conflict("Recovery stopped: destination or receipt preimages do not match a valid transaction boundary.")
    return steps[applied:]


def _check_worker_inputs(resource, files, current, targets, receipts, worker, owned):
    source_name = os.fsencode(resource / PAYLOAD_ROOT) + b"/"
    if os.name != "nt" and (len(source_name) > 4096
                             or any(char in source_name for char in (b"\\", b"\n", b"\r"))):
        raise Conflict("The resource path cannot be used by the companion verifier.")
    if any(len(phase[1][0]) > WORKER_CONTROL_LIMIT for phase in receipts.values()):
        raise Conflict("A target receipt exceeds the companion verifier size limit.")
    directories = {resource, resource / ".mcp-reaper"}
    for relative in owned:
        target = targets[relative]
        path = _destination(resource, relative)
        directories.update(parent for parent in path.parents if parent.is_relative_to(resource))
        if len(target[0]) > (WORKER_CONTROL_LIMIT if relative == WORKER_MANIFEST_RELATIVE
                             else WORKER_EXECUTABLE_LIMIT if relative == worker["executable_path"]
                             else WORKER_MODULE_LIMIT):
            raise Conflict(f"Target exceeds the companion verifier size limit: {relative}")
        if target[1] is not None and target[1] & 0o022:
            raise Conflict(f"The companion generation contains a group- or world-writable file: {relative}")
        if _fingerprint(current[relative]) == files[relative]["after"]:
            info = _metadata(path)
            if os.name == "nt":
                with _directory_handle(resource, path.parent.relative_to(resource).parts):
                    _check_private(info, path, allowed_permissions=0o055 if DESTINATION_RE.fullmatch(relative) else 0)
            elif info is None or info.st_uid != os.geteuid() or (
                    not DESTINATION_RE.fullmatch(relative) and info.st_nlink != 1):
                raise Conflict(f"The companion generation contains an unowned or linked file: {relative}")
    for directory in directories:
        info = _metadata(directory)
        if info is not None:
            if os.name == "nt":
                with _directory_handle(resource, directory.relative_to(resource).parts):
                    _check_private(info, directory, directory=True, allowed_permissions=0o055)
            elif not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise Conflict(f"The companion generation requires an owned directory: {directory}")


def _apply_step(resource, directory, relative, before, target):
    data, mode = target
    with _directory_handle(resource, Path(relative).parts[:-1], create=data is not None) as parent:
        destination = _destination(resource, relative)
        if _fingerprint(_resource_file(resource, relative)) != before:
            raise Conflict(f"Recovery stopped: destination changed after preflight: {relative}")
        name = destination if parent is None else destination.name
        if data is None:
            os.unlink(name, dir_fd=parent)
        else:
            with _directory_handle(resource, directory.relative_to(resource).parts) as work:
                scratch = directory / "apply"
                if (info := _metadata(scratch)) is not None:
                    _check_private(info, scratch, allowed_permissions=0o077)
                    os.unlink(scratch if work is None else scratch.name, dir_fd=work)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                descriptor = os.open(scratch if work is None else scratch.name, flags, 0o600, dir_fd=work)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    if mode is not None:
                        os.fchmod(handle.fileno(), mode)
                    os.fsync(handle.fileno())
                _atomic_replace(scratch, destination, source_dir=work, destination_dir=parent)
                if work is not None:
                    os.fsync(work)
        if parent is not None:
            os.fsync(parent)


def _prune_empty(resource, relative):
    path = _safe_join(resource, relative, directory=True)
    if path.is_dir() and not any(path.iterdir()):
        with _directory_handle(resource, Path(relative).parts[:-1]) as parent:
            _metadata(path)
            os.rmdir(path if parent is None else path.name, dir_fd=parent)
            if parent is not None:
                os.fsync(parent)


def _replay(resource, directory, journal, steps):
    with ExitStack() as parents:
        if os.name == "nt" and journal["worker"]["after"] is not None:
            # Recheck the full companion chain after journal planning. Keep
            # the checked Windows handles through the final receipt publish.
            parents.enter_context(_directory_handle(
                resource, Path(WORKER_BIN_DIR).parts, create=True, companion=True))
        for relative, before, target, _ in steps:
            _apply_step(resource, directory, relative, before, target)
    if journal["worker"]["before"] is not None and journal["worker"]["after"] is None:
        _prune_empty(resource, WORKER_BIN_DIR)
    if journal["startup_mode"] == "uninstall":
        _prune_empty(resource, PAYLOAD_ROOT)
    # A crash while removing staged data cannot leave an active, truncated
    # journal. The renamed directory is no longer a replay candidate.
    finished = directory.parent.parent / f".finished-{directory.name}"
    with _directory_handle(resource, TRANSACTION_RELATIVE):
        _atomic_replace(directory, finished)
        _fsync_directory(directory.parent)
        _fsync_directory(finished.parent)
        shutil.rmtree(finished)
        _fsync_directory(finished.parent)


def _recover_locked(resource):
    outcomes = []
    for directory in _pending_directories(resource):
        data, _ = _read_file(directory / "transaction.json", resource, private=True)
        if data is None:
            raise Conflict(f"Transaction journal is missing: {directory}")
        journal = _json_object(data, "Transaction journal")
        steps = _transaction_steps(
            resource, journal, directory.name, lambda names: _read_stages(resource, directory, names))
        _replay(resource, directory, journal, steps)
        outcomes.append({"state": "recovered", "transaction": str(directory)})
    return outcomes


def _execute_generation(resource, journal, stages):
    steps = _transaction_steps(resource, journal, journal["transaction_id"], lambda names: stages, fresh=True)
    if not steps:
        return False
    root = _transaction_root(resource)
    directory = root / journal["transaction_id"]
    preparing = root.parent / f".prepare-{directory.name}"
    with _directory_handle(resource, TRANSACTION_RELATIVE, create=True):
        if os.name == "nt":
            _windows_filesystem().mkdir_private(preparing)
        else:
            preparing.mkdir(mode=0o700)
        try:
            staging = preparing / "staging"
            with _directory_handle(resource, staging.relative_to(resource).parts, create=True):
                for name, data in stages.items():
                    _atomic_write(staging / name, data, 0o600)
                _fsync_directory(staging)
                _atomic_write(preparing / "transaction.json", _json_bytes(journal), 0o600)
            _atomic_replace(preparing, directory)
            _fsync_directory(root)
            _fsync_directory(preparing.parent)
        finally:
            if preparing.is_dir():
                shutil.rmtree(preparing)
    _replay(resource, directory, journal, steps)
    return True


def _canonical_resource(resource_dir):
    resource = Path(resource_dir)
    if not resource.is_dir():
        raise MissingPrerequisite(f"REAPER resource directory does not exist: {resource}")
    return Path(os.path.realpath(resource))


def _read_install_state(resource, install_id):
    identity = resource_identity(resource)
    main_file = _resource_file(resource, MAIN_RECEIPT)
    worker_file = _resource_file(resource, WORKER_RECEIPT)
    main = _parse_receipt(main_file[0])
    worker = _parse_receipt(worker_file[0], worker=True)
    _check_receipt_identity(main, identity, install_id)
    owner = main or worker
    install_id = install_id if install_id is not None else (
        owner["install_id"] if owner else _derived_install_id(identity))
    if not isinstance(install_id, str) or not INSTALL_ID_RE.fullmatch(install_id):
        raise Conflict("The requested install_id is invalid.")
    _check_receipt_identity(worker, identity, install_id)
    return identity, install_id, main, worker, main_file, worker_file


def _planned_receipt_file(old, old_file, target):
    if old == target:
        return old_file
    return (None, None) if target is None else (_json_bytes(target), _write_mode(0o600))


def _check_replacement(relative, current_sha, expected_sha, old_sha, *,
                       adopt_existing, replace_modified, replace_unrelated):
    if current_sha is None:
        return
    if current_sha == expected_sha:
        if old_sha is None and not adopt_existing:
            raise Conflict(f"{relative} already exists and is unowned; pass --adopt-existing for identical files.")
    elif old_sha is None:
        if not replace_unrelated:
            raise Conflict(f"{relative} already exists and is unowned; pass --replace-unrelated to replace it.")
    elif current_sha != old_sha and not replace_modified:
        raise Conflict(f"{relative} was modified after installation; pass --replace-modified to replace it.")


def _plan_generation(resource, *, records=None, version=None, bridge_digest=None, install_id=None,
                     startup=None, verified_worker=None, adjacent_worker=None, require_companion=False,
                     adopt_existing=False, replace_modified=False, replace_unrelated=False):
    identity, install_id, before_main, before_worker, main_file, worker_file = _read_install_state(
        resource, install_id)
    uninstalling = records is None
    result = {"ok": True, "action": "uninstall" if uninstalling else "install",
              "resource_identity": identity}
    if uninstalling and before_main is None:
        return None, {}, dict(result, ok=False, reason="not_installed")
    result["install_id"] = install_id
    mode = "uninstall" if uninstalling else {True: "enable", False: "disable", None: "preserve"}[startup]
    startup_file = _resource_file(resource, STARTUP_RELATIVE)
    startup_target, startup_receipt = _startup_transition(resource, mode, install_id, before_main, startup_file)
    after_main = None if uninstalling else _new_receipt(
        install_id=install_id, version=version, identity=identity, bridge_digest=bridge_digest,
        records=records, startup=startup_receipt)

    before_owned = _owned_files(before_main, before_worker)
    desired = {}
    after_worker = None
    worker_report = adjacent_worker or {"state": "not_provisioned"}
    if verified_worker is not None:
        after_worker, desired = _new_worker(verified_worker, after_main)
        worker_report = _worker_report(after_worker, "installed")
    elif not uninstalling and before_main and before_worker \
            and before_main["manifest_sha256"] == bridge_digest:
        try:
            _validate_installed_pair(
                before_main, before_worker,
                _resource_file(resource, WORKER_MANIFEST_RELATIVE, private=os.name == "nt"),
                _resource_file(resource, before_worker["executable_path"], private=os.name == "nt"))
        except Conflict:
            # The old bytes cannot authorize the target. Treat them as retired.
            pass
        else:
            after_worker = before_worker
            worker_report = _worker_report(after_worker, "existing_verified")
    if require_companion and after_worker is None:
        raise MissingPrerequisite(
            "--require-companion needs a verified installed pair; provide a matched --companion on a supported host.")
    if after_worker:
        runtime_version = _payload_bridge_version(records)
        if runtime_version is not None and runtime_version != after_worker["bridge_version"]:
            raise Conflict("The payload runtime version does not match the companion.")
        after_main["source"] = _main_source_from_worker(after_worker)

    states = {}
    stages = {}
    writes, removed, preserved, preserved_worker = [], [], [], []

    def record_change(relative, current, target):
        before, after = _fingerprint(current), _fingerprint(target)
        stage = _stage_name(relative) if after is not None and after != before else None
        if stage is not None:
            stages[stage] = target[0]
        states[relative] = {"before": before, "after": after, "stage": stage}

    target_modules = {record["destination"]: record["data"] for record in records or ()}
    after_owned = _owned_files(after_main, after_worker)
    _check_transaction_paths(resource, before_owned.keys() | after_owned.keys())
    for relative in sorted(before_owned.keys() | after_owned.keys()):
        current = _resource_file(resource, relative)
        sha = None if current[0] is None else sha256_bytes(current[0])
        module = DESTINATION_RE.fullmatch(relative) is not None
        if relative in after_owned:
            target = desired.get(relative, current)
            if relative in target_modules:
                target = (target_modules[relative], current[1] if sha is not None else _write_mode(0o600))
            _check_replacement(
                relative, sha, after_owned[relative], before_owned.get(relative),
                adopt_existing=adopt_existing, replace_modified=replace_modified,
                replace_unrelated=replace_unrelated)
            if module and current != target:
                writes.append(relative)
        elif sha == before_owned[relative]:
            target = (None, None)
            if module:
                removed.append(relative)
        else:
            target = current
            if sha is not None:
                (preserved if module else preserved_worker).append(relative)
        record_change(relative, current, target)
    record_change(STARTUP_RELATIVE, startup_file, startup_target)

    if not after_worker and before_worker:
        if uninstalling:
            state = "removed_modified_preserved" if preserved_worker else "removed"
        else:
            state = "stale_preserved" if preserved_worker else "retired_stale"
        worker_report = {"state": state, "preserved": preserved_worker,
                         "bridge_version": before_worker["bridge_version"]}

    journal = {
        "schema_version": TRANSACTION_SCHEMA_VERSION,
        "kind": "mcp-reaper-transaction",
        "transaction_id": uuid.uuid4().hex,
        "resource_identity": identity,
        "install_id": install_id,
        "files": states,
        "startup_mode": mode,
        "startup_preimage": (startup_file[0].decode("utf-8")
                             if startup_file[0] is not None and startup_file != startup_target else None),
        "main": {
            "before": _receipt_image(main_file),
            "after": _receipt_image(_planned_receipt_file(before_main, main_file, after_main)),
        },
        "worker": {
            "before": _receipt_image(worker_file),
            "after": _receipt_image(_planned_receipt_file(before_worker, worker_file, after_worker)),
        },
    }
    if uninstalling:
        result.update(removed=removed, startup=before_main["startup"]["state"])
    else:
        result.update(written=writes, retired=removed, startup=startup_receipt,
                      package_version=version, receipt=str(_destination(resource, MAIN_RECEIPT)))
    result.update(preserved=preserved, companion=worker_report)
    return journal, stages, result


def _pending_preview(resource, action):
    _check_transaction_paths(resource)
    directories = _pending_directories(resource)
    if directories:
        return {"ok": False, "action": action, "dry_run": True, "blocked": True,
                "reason": "pending_recovery", "resource_identity": resource_identity(resource),
                "pending_transactions": len(directories), "recovered": []}
    return None


def _generation_report(resource, *, dry_run=False, **options):
    _check_transaction_paths(resource)
    if options.get("require_companion") and os.name != "nt" and not (
            POSIX_WORKER_VERIFIER.is_file() and os.access(POSIX_WORKER_VERIFIER, os.X_OK)):
        raise MissingPrerequisite("--require-companion needs an executable /usr/bin/perl on this host.")
    if dry_run:
        journal, stages, result = _plan_generation(resource, **options)
        result.update(dry_run=True, recovered=[])
        if journal is not None:
            result["unchanged"] = not _transaction_steps(
                resource, journal, journal["transaction_id"], lambda names: stages, fresh=True)
        if result["ok"] and result["action"] == "install":
            result.update(writes=result.pop("written"), retire=result.pop("retired"))
            if result["companion"]["state"] == "installed":
                result["companion"]["state"] = "would_install"
        return result
    with ResourceLock(resource):
        recovered = _recover_locked(resource)
        journal, stages, result = _plan_generation(resource, **options)
        if journal is not None:
            result["unchanged"] = not _execute_generation(resource, journal, stages)
        result["recovered"] = recovered
        return result


def _install_generation(resource, records, version, bridge_digest, **options):
    return _generation_report(resource, records=records, version=version, bridge_digest=bridge_digest, **options)


def install(resource_dir, payload_dir, *, manifest_path=None, version=None, install_id=None,
            startup=None, adopt_existing=False, replace_modified=False,
            replace_unrelated=False, companion=None, companion_manifest=None,
            require_companion=False, dry_run=False):
    resource = _canonical_resource(resource_dir)
    if dry_run and (pending := _pending_preview(resource, "install")):
        return pending
    records, version, bridge_digest = _load_payload(payload_dir, manifest_path, version)
    verified_worker = None
    adjacent_worker = None
    if companion is not None:
        found = _worker_manifest_paths(payload_dir, companion, companion_manifest)
        if found is None:
            raise MissingPrerequisite("No artifact-worker.json was found for the requested companion.")
        source_manifest, source_root = found
        expected_owner = _expected_owner_for_path(payload_dir, source_manifest)
        verified_worker = _verify_worker_source(
            source_manifest, source_root, expected_version=version, companion=companion,
            expected_owner=expected_owner)
        installed_resource = None
        if expected_owner == "mcp-reaper-install" and source_manifest.parent.parent.name == "Scripts" \
                and source_manifest.parent.name == "mcp-reaper":
            installed_resource = source_manifest.parents[2]
        _verify_bridge_pair(verified_worker, bridge_digest, installed_resource=installed_resource)
    else:
        adjacent_worker = _adjacent_worker(payload_dir, version, bridge_digest)
    return _install_generation(
        resource, records, version, bridge_digest, install_id=install_id, startup=startup,
        adopt_existing=adopt_existing, replace_modified=replace_modified, replace_unrelated=replace_unrelated,
        verified_worker=verified_worker, adjacent_worker=adjacent_worker,
        require_companion=require_companion, dry_run=dry_run)


def uninstall(resource_dir, *, dry_run=False):
    resource = _canonical_resource(resource_dir)
    if dry_run and (pending := _pending_preview(resource, "uninstall")):
        return pending
    return _generation_report(resource, dry_run=dry_run)


def status(resource_dir):
    resource = _canonical_resource(resource_dir)
    pending = _pending_directories(resource)
    identity, _, receipt, worker, _, _ = _read_install_state(resource, None)
    return {
        "ok": True, "installed": receipt is not None, "resource_identity": identity,
        "receipt": receipt, "artifact_worker": worker,
        "pending_transactions": len(pending),
    }


def recover(resource_dir):
    resource = _canonical_resource(resource_dir)
    _check_transaction_paths(resource)
    with ResourceLock(resource):
        outcomes = _recover_locked(resource)
        identity, _, receipt, _, _, _ = _read_install_state(resource, None)
    return {"ok": True, "action": "recover", "resource_identity": identity,
            "outcomes": outcomes, "receipt": receipt}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_install_arguments(command_parser):
        command_parser.add_argument("--resource-dir", required=True)
        command_parser.add_argument("--payload", required=True)
        command_parser.add_argument("--manifest")
        command_parser.add_argument("--version")
        command_parser.add_argument("--install-id")
        startup = command_parser.add_mutually_exclusive_group()
        startup.add_argument("--startup", dest="startup", action="store_true", default=None)
        startup.add_argument("--no-startup", dest="startup", action="store_false")
        command_parser.add_argument("--adopt-existing", action="store_true")
        command_parser.add_argument("--replace-modified", action="store_true")
        command_parser.add_argument("--replace-unrelated", action="store_true")
        command_parser.add_argument("--companion", nargs="?", const="auto",
                                    help="Install the archive-paired artifact worker (path, or omit value for the adjacent archive helper).")
        command_parser.add_argument("--companion-manifest")
        command_parser.add_argument("--require-companion", action="store_true")
        command_parser.add_argument("--dry-run", action="store_true")

    install_parser = subparsers.add_parser("install")
    add_install_arguments(install_parser)
    upgrade_parser = subparsers.add_parser("upgrade", help="Alias for install with an existing receipt.")
    add_install_arguments(upgrade_parser)

    uninstall_parser = subparsers.add_parser("uninstall")
    uninstall_parser.add_argument("--resource-dir", required=True)
    uninstall_parser.add_argument("--dry-run", action="store_true")

    provision_parser = subparsers.add_parser(
        "provision-worker",
        help="Provision repo Lua plus a matched target binary and private worker receipt.")
    provision_parser.add_argument("--resource-dir", required=True)
    provision_parser.add_argument("--bridge-dir", required=True)
    provision_parser.add_argument("--binary", required=True)
    provision_parser.add_argument("--target")
    provision_parser.add_argument("--version")
    provision_parser.add_argument("--source-commit")
    provision_parser.add_argument("--expected-source-sha256")
    provision_parser.add_argument("--source-root")
    provision_parser.add_argument("--source-manifest")
    provision_parser.add_argument("--install-id")

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--resource-dir", required=True)

    recover_parser = subparsers.add_parser("recover")
    recover_parser.add_argument("--resource-dir", required=True)

    arguments = parser.parse_args(argv)
    try:
        if arguments.command in {"install", "upgrade"}:
            result = install(
                arguments.resource_dir, arguments.payload,
                manifest_path=arguments.manifest, version=arguments.version,
                install_id=arguments.install_id, startup=arguments.startup,
                adopt_existing=arguments.adopt_existing,
                replace_modified=arguments.replace_modified,
                replace_unrelated=arguments.replace_unrelated,
                companion=arguments.companion,
                companion_manifest=arguments.companion_manifest,
                require_companion=arguments.require_companion,
                dry_run=arguments.dry_run,
            )
            if arguments.command == "upgrade":
                result["action"] = "upgrade"
        elif arguments.command == "uninstall":
            result = uninstall(arguments.resource_dir, dry_run=arguments.dry_run)
        elif arguments.command == "provision-worker":
            result = provision_private_worker(
                arguments.resource_dir, arguments.bridge_dir, arguments.binary,
                target=arguments.target, version=arguments.version,
                source_commit_value=arguments.source_commit,
                expected_source_sha256=arguments.expected_source_sha256,
                source_root=arguments.source_root,
                source_manifest=arguments.source_manifest,
                install_id=arguments.install_id)
        elif arguments.command == "status":
            result = status(arguments.resource_dir)
        else:
            result = recover(arguments.resource_dir)
    except Conflict as error:
        print(json.dumps({"ok": False, "reason": str(error)}, sort_keys=True))
        return 1
    except MissingPrerequisite as error:
        print(json.dumps({"ok": False, "reason": str(error), "blocked": True}, sort_keys=True))
        return 2
    except OSError as error:
        print(json.dumps({"ok": False, "reason": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
