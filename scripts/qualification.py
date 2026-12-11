#!/usr/bin/env python3
"""Immutable qualification profiles and per-context capability rows (EVD-01).

This module is deliberately dependency free.  It is both the command line
entry point used by ``scripts/build-coverage.py`` and the importable API used by
the native harness scripts and the adversarial coverage tests.

The public API is intentionally small and documented in ``__all__``.  All file
references are verified against a bundle root before their bytes are used.  A
reference is rejected when its path escapes the root, resolves through a
symlink outside the root, has the wrong byte count or has the wrong SHA-256.

Generated profile records and capability rows are validated against the
checked-in planned schemas, not against hand written shape checks alone.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence
from urllib.parse import urldefrag

try:  # Python 3.11+
    from datetime import datetime, timezone
except ImportError:  # pragma: no cover - Python 3.9/3.10 always provide this
    raise

ROOT = Path(__file__).resolve().parents[1]
PLANNED = ROOT / "schemas" / "planned"
DEFAULT_CONTEXTS = ROOT / "schemas" / "qualification-contexts.json"
INVENTORY_SCHEMA = ROOT / "schemas" / "api-inventory-artifact.json"

TARGETS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
)
TARGET_FAMILY = {
    "x86_64-unknown-linux-gnu": ("linux", "x86_64"),
    "aarch64-unknown-linux-gnu": ("linux", "arm64"),
    "x86_64-pc-windows-msvc": ("windows", "x86_64"),
    "aarch64-pc-windows-msvc": ("windows", "arm64"),
    "aarch64-apple-darwin": ("macos", "arm64"),
    "x86_64-apple-darwin": ("macos", "x86_64"),
}
KINDS = (
    "api",
    "action",
    "provider",
    "tool",
    "workflow",
    "composition",
    "preference",
    "transport",
)
STATUSES = ("passed", "failed", "blocked", "untested", "unsupported", "reopened")
ROUTES = (
    "domain_tool",
    "generated_call",
    "section_action",
    "trusted_script",
    "native_script",
    "native_extension",
    "stdio",
    "none",
)
PROFILE_ID_FIELDS = (
    "target",
    "os_version",
    "reaper_build",
    "lua_version",
    "bridge_version",
    "commit",
    "inventory_sha256",
    "fixture_bundle_sha256",
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UTC_RE = re.compile(
    r"^[0-9]{4}-(0[1-9]|1[0-2])-([0-2][0-9]|3[01])T"
    r"([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z$"
)
CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
FILE_PATH_RE = re.compile(r"^[a-zA-Z0-9_-][a-zA-Z0-9._-]*(/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)*$")
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024 * 1024
ROW_BYTES_LIMIT = 1024 * 1024
SHARD_ROWS_LIMIT = 4096
SHARD_COUNT_LIMIT = 8192


class QualificationError(ValueError):
    """A deterministic fail-closed qualification error."""


def fail(message: str) -> None:
    raise QualificationError(message)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_bytes(value: Any) -> bytes:
    """Compact, sorted, UTF-8 canonical JSON used for identities."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def pretty_json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_value(value: Any) -> str:
    return sha256_bytes(canonical_json_bytes(value))


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            fail(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def loads_strict(text: str, source: str = "<string>") -> Any:
    def reject_constant(value: str) -> Any:
        fail(f"{source}: non-finite JSON number {value}")

    try:
        return json.loads(
            text,
            object_pairs_hook=_object_pairs,
            parse_constant=reject_constant,
        )
    except QualificationError:
        raise
    except Exception as error:  # noqa: BLE001 - report the original parser detail
        fail(f"{source}: invalid JSON: {error}")


def read_bytes(path: Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as error:
        fail(f"cannot read {path}: {error}")


def load_json(path: Path) -> Any:
    raw = read_bytes(path)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        fail(f"{path}: not UTF-8: {error}")
    return loads_strict(text, str(path))


def parse_utc(value: Any, label: str) -> str:
    if not isinstance(value, str) or not UTC_RE.match(value):
        fail(f"{label}: expected a UTC second timestamp such as 2026-01-01T12:00:00Z")
    return value


# ---------------------------------------------------------------------------
# Safe bundle-relative file references


def _relative_parts(path: str, label: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path:
        fail(f"{label}: path must be a non-empty string")
    if "\x00" in path:
        fail(f"{label}: NUL byte in path")
    if "\\" in path or path.startswith("/"):
        fail(f"{label}: path must be bundle-relative POSIX syntax")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        fail(f"{label}: path contains an escaped or empty segment: {path!r}")
    return tuple(parts)


def safe_resolve(root: Path, relative: str, label: str = "file") -> Path:
    """Resolve a bundle-relative path, rejecting escapes and external symlinks."""

    if not isinstance(relative, str) or not FILE_PATH_RE.fullmatch(relative):
        fail(f"{label}: path is not canonical bundle-relative syntax: {relative!r}")
    parts = _relative_parts(relative, label)
    base = Path(root).resolve(strict=True)
    try:
        target = base.joinpath(*parts).resolve(strict=True)
    except OSError as error:
        fail(f"{label}: cannot resolve {relative!r}: {error}")
    if target != base and base not in target.parents:
        fail(f"{label}: path resolves outside the bundle root: {relative!r}")
    return target


def verify_file(root: Path, reference: Mapping[str, Any], label: str = "file") -> bytes:
    """Verify one ``{path,bytes,sha256}`` reference and return its bytes."""

    if not isinstance(reference, Mapping):
        fail(f"{label}: expected a file reference object")
    extra = set(reference) - {"path", "bytes", "sha256"}
    missing = {"path", "bytes", "sha256"} - set(reference)
    if extra or missing:
        fail(f"{label}: file reference fields are {sorted(missing)} missing / {sorted(extra)} extra")
    path = reference["path"]
    size = reference["bytes"]
    digest = reference["sha256"]
    if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_EVIDENCE_BYTES:
        fail(f"{label}: invalid byte count")
    if not isinstance(digest, str) or not SHA256_RE.match(digest):
        fail(f"{label}: invalid SHA-256")
    target = safe_resolve(root, path, label)
    if not target.is_file():
        fail(f"{label}: not a regular file: {path}")
    data = read_bytes(target)
    if len(data) != size:
        fail(f"{label}: length mismatch for {path}: expected {size}, found {len(data)}")
    actual = sha256_bytes(data)
    if actual != digest:
        fail(f"{label}: digest mismatch for {path}: expected {digest}, found {actual}")
    return data


def file_reference(root: Path, relative: str, label: str = "file") -> dict[str, Any]:
    target = safe_resolve(root, relative, label)
    if not target.is_file():
        fail(f"{label}: not a regular file: {relative}")
    data = read_bytes(target)
    return {"path": relative, "bytes": len(data), "sha256": sha256_bytes(data)}


def directory_digest(root: Path) -> str:
    """Stable digest of every regular file in a fixture directory.

    Symlinks are allowed only when they resolve inside ``root``.  The digest
    covers the bundle-relative path, byte count and bytes, so reordering the
    operating system directory entries cannot change it.
    """

    base = Path(root).resolve(strict=True)
    if not base.is_dir():
        fail(f"fixture bundle is not a directory: {root}")
    entries: list[tuple[str, bytes]] = []
    for directory, names, files in os.walk(base, followlinks=False):
        names.sort()
        for name in sorted(files):
            path = Path(directory) / name
            resolved = path.resolve(strict=True)
            if resolved != base and base not in resolved.parents:
                fail(f"fixture bundle symlink escapes root: {path}")
            relative = path.relative_to(base).as_posix()
            entries.append((relative, read_bytes(resolved)))
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for relative, data in entries:
        encoded = relative.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# A small dependency-free JSON Schema 2020-12 subset validator.
#
# The planned contracts use only the keywords below.  Supporting them here
# lets the offline tests assert that generated records satisfy the checked-in
# schemas without adding a third-party Python package to CI.


class SchemaValidationError(QualificationError):
    pass


class SchemaValidator:
    """Reuse immutable schema documents and references, never validation results."""

    def __init__(self, root_schema: Path):
        self.root_schema = Path(root_schema).resolve(strict=True)
        self._cache: dict[Path, Any] = {}
        self._references: dict[tuple[str, Path], tuple[Any, Path]] = {}

    def _document(self, path: Path) -> Any:
        path = path.resolve(strict=True)
        if path not in self._cache:
            self._cache[path] = load_json(path)
        return self._cache[path]

    def _pointer(self, document: Any, pointer: str, label: str) -> Any:
        if not pointer:
            return document
        current = document
        for raw in pointer.lstrip("/").split("/"):
            token = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(current, list):
                try:
                    current = current[int(token)]
                except (IndexError, ValueError):
                    fail(f"{label}: unresolved schema pointer #{pointer}")
            elif isinstance(current, dict) and token in current:
                current = current[token]
            else:
                fail(f"{label}: unresolved schema pointer #{pointer}")
        return current

    def _resolve(self, reference: str, current_path: Path, label: str) -> tuple[Any, Path]:
        key = (reference, current_path)
        if key in self._references:
            return self._references[key]
        filename, pointer = urldefrag(reference)
        if not filename:
            document, path = self._document(current_path), current_path
        elif filename.startswith("https://mcp-reaper.local/"):
            path = ROOT / filename.removeprefix("https://mcp-reaper.local/")
            document = self._document(path)
        else:
            path = (current_path.parent / filename).resolve(strict=True)
            document = self._document(path)
        resolved = self._pointer(document, pointer, label), path
        self._references[key] = resolved
        return resolved

    def validate(self, instance: Any, *, root_schema: Path | None = None) -> None:
        schema_path = Path(root_schema).resolve(strict=True) if root_schema else self.root_schema
        schema = self._document(schema_path)
        self._check(instance, schema, schema_path, "$", ())

    def _check(
        self,
        value: Any,
        schema: Any,
        schema_path: Path,
        location: str,
        stack: tuple[tuple[Path, str], ...],
    ) -> None:
        if schema is True:
            return
        if schema is False:
            raise SchemaValidationError(f"{location}: schema forbids this value")
        if not isinstance(schema, dict):
            fail(f"{location}: invalid schema object")

        if "$ref" in schema:
            target, path = self._resolve(schema["$ref"], schema_path, location)
            marker = (path, schema["$ref"])
            if marker in stack:
                fail(f"{location}: recursive schema reference {schema['$ref']}")
            self._check(value, target, path, location, stack + (marker,))
            # Sibling keywords next to $ref are evaluated by 2020-12.  The
            # planned schemas only use sibling keywords on plain objects.
            remainder = {key: item for key, item in schema.items() if key != "$ref"}
            if remainder:
                self._check(value, remainder, schema_path, location, stack)

        if "allOf" in schema:
            for index, item in enumerate(schema["allOf"]):
                self._check(value, item, schema_path, f"{location}.allOf[{index}]", stack)

        if "anyOf" in schema:
            matches = 0
            for item in schema["anyOf"]:
                try:
                    self._check(value, item, schema_path, location, stack)
                    matches += 1
                except SchemaValidationError:
                    pass
            if not matches:
                raise SchemaValidationError(f"{location}: no anyOf branch matched")

        if "oneOf" in schema:
            matches = 0
            for item in schema["oneOf"]:
                try:
                    self._check(value, item, schema_path, location, stack)
                    matches += 1
                except SchemaValidationError:
                    pass
            if matches != 1:
                raise SchemaValidationError(f"{location}: expected exactly one oneOf branch, matched {matches}")

        if "not" in schema:
            try:
                self._check(value, schema["not"], schema_path, location, stack)
            except SchemaValidationError:
                pass
            else:
                raise SchemaValidationError(f"{location}: matched a forbidden schema")

        if "if" in schema:
            try:
                self._check(value, schema["if"], schema_path, location, stack)
                condition = True
            except SchemaValidationError:
                condition = False
            if condition and "then" in schema:
                self._check(value, schema["then"], schema_path, f"{location}.then", stack)
            elif not condition and "else" in schema:
                self._check(value, schema["else"], schema_path, f"{location}.else", stack)

        if "const" in schema and value != schema["const"]:
            raise SchemaValidationError(f"{location}: expected const {schema['const']!r}")
        if "enum" in schema and value not in schema["enum"]:
            raise SchemaValidationError(f"{location}: value {value!r} is not in enum")

        expected_types = schema.get("type")
        if expected_types is not None:
            if isinstance(expected_types, str):
                expected_types = [expected_types]
            if not any(self._is_type(value, item) for item in expected_types):
                raise SchemaValidationError(
                    f"{location}: expected type {expected_types}, found {type(value).__name__}"
                )

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise SchemaValidationError(f"{location}: shorter than {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise SchemaValidationError(f"{location}: longer than {schema['maxLength']}")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                raise SchemaValidationError(f"{location}: does not match {schema['pattern']}")
            if schema.get("format") == "date-time" and not UTC_RE.match(value):
                raise SchemaValidationError(f"{location}: invalid date-time")

        if isinstance(value, bool):
            pass
        elif isinstance(value, int):
            if "minimum" in schema and value < schema["minimum"]:
                raise SchemaValidationError(f"{location}: less than {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                raise SchemaValidationError(f"{location}: greater than {schema['maximum']}")

        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                raise SchemaValidationError(f"{location}: fewer than {schema['minItems']} items")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                raise SchemaValidationError(f"{location}: more than {schema['maxItems']} items")
            if schema.get("uniqueItems"):
                encoded = [canonical_json_bytes(item) for item in value]
                if len(set(encoded)) != len(encoded):
                    raise SchemaValidationError(f"{location}: duplicate array items")
            if "items" in schema:
                for index, item in enumerate(value):
                    self._check(item, schema["items"], schema_path, f"{location}[{index}]", stack)
            if "contains" in schema and not any(
                self._matches(item, schema["contains"], schema_path, stack) for item in value
            ):
                raise SchemaValidationError(f"{location}: no item matched contains")

        if isinstance(value, dict):
            required = schema.get("required", [])
            missing = [key for key in required if key not in value]
            if missing:
                raise SchemaValidationError(f"{location}: missing required fields {missing}")
            properties = schema.get("properties", {})
            for key, item in value.items():
                child = f"{location}.{key}"
                if key in properties:
                    self._check(item, properties[key], schema_path, child, stack)
                    continue
                extra = schema.get("additionalProperties", True)
                if extra is False:
                    raise SchemaValidationError(f"{location}: unexpected field {key!r}")
                if isinstance(extra, dict):
                    self._check(item, extra, schema_path, child, stack)

    def _matches(self, value: Any, schema: Any, schema_path: Path, stack: tuple[Path, ...]) -> bool:
        try:
            self._check(value, schema, schema_path, "<contains>", stack)
            return True
        except SchemaValidationError:
            return False

    @staticmethod
    def _is_type(value: Any, expected: str) -> bool:
        if expected == "null":
            return value is None
        if expected == "boolean":
            return isinstance(value, bool)
        if expected == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if expected == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected == "string":
            return isinstance(value, str)
        if expected == "array":
            return isinstance(value, list)
        if expected == "object":
            return isinstance(value, dict)
        fail(f"unsupported schema type {expected!r}")


def validate_planned(instance: Any, schema_path: str | Path) -> None:
    path = Path(schema_path)
    if not path.is_absolute():
        path = ROOT / path
    SchemaValidator(path).validate(instance)


def validate_planned_pointer(instance: Any, schema_path: str | Path, pointer: str) -> None:
    """Validate one exported subschema such as ``#/$defs/profile_summary``."""

    path = Path(schema_path)
    if not path.is_absolute():
        path = ROOT / path
    validator = SchemaValidator(path)
    document = validator._document(path.resolve(strict=True))
    schema = validator._pointer(document, pointer.lstrip("#"), "exported subschema")
    validator._check(instance, schema, path.resolve(strict=True), "$", ())


# ---------------------------------------------------------------------------
# Inventory and release inventory


def load_inventory(path: Path, *, validate_schema: bool = True) -> dict[str, Any]:
    inventory = load_json(path)
    if validate_schema:
        validate_planned(inventory, INVENTORY_SCHEMA)
    catalogs = inventory.get("catalogs")
    if not isinstance(catalogs, dict):
        fail(f"{path}: inventory catalogs must be an object")
    metadata = inventory.get("inventory")
    if not isinstance(metadata, dict):
        fail(f"{path}: inventory metadata must be an object")
    for category in ("apis", "actions", "extensions"):
        rows = catalogs.get(category)
        if not isinstance(rows, dict):
            fail(f"{path}: catalogs.{category} must be an object")
        if metadata.get("counts", {}).get(category) != len(rows):
            fail(
                f"{path}: catalogs.{category} count mismatch: "
                f"metadata says {metadata.get('counts', {}).get(category)!r}, found {len(rows)}"
            )
    for key, row in catalogs["apis"].items():
        if not isinstance(row, dict):
            fail(f"{path}: API {key!r} is not an object")
        expected = f"{row.get('namespace')}.{row.get('name')}"
        if key != expected:
            fail(f"{path}: API catalog key {key!r} does not equal its namespace/name {expected!r}")
    for key, row in catalogs["actions"].items():
        if not isinstance(row, dict):
            fail(f"{path}: action {key!r} is not an object")
        expected = f"{int(row.get('section_id', -1)):05d}:{int(row.get('command_id', -1)):010d}"
        if key != expected:
            fail(f"{path}: action catalog key {key!r} does not equal its section/command {expected!r}")
    for key, row in catalogs["extensions"].items():
        if not isinstance(row, dict):
            fail(f"{path}: extension {key!r} is not an object")
        if key != row.get("id"):
            fail(f"{path}: extension catalog key {key!r} does not equal its id {row.get('id')!r}")
    return inventory


def provider_records(inventory: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Return every provider identity, including installed-only declarations."""

    result: dict[str, dict[str, Any]] = {}
    extensions = inventory.get("catalogs", {}).get("extensions", {})
    for key, row in extensions.items():
        result[key] = {
            "id": row.get("id", key),
            "name": row.get("name", key),
            "availability": row.get("availability", "absent"),
            "version": row.get("version"),
            "installed": row.get("installed"),
            "api_count": row.get("api_count"),
        }
    qualification = inventory.get("qualification", {})
    for row in qualification.get("providers", []):
        provider_id = row.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            fail("inventory provider record has no id")
        if provider_id not in result:
            result[provider_id] = {
                "id": provider_id,
                "name": row.get("name", provider_id),
                "availability": row.get("availability", "absent"),
                "version": row.get("version"),
                "installed": row.get("availability") in ("runtime_export", "installed_only"),
                "api_count": row.get("api_count"),
            }
    return result


def inventory_entries(inventory: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Enumerate exact catalog keys and provider declarations.

    ``entry_key`` is the original map key, preserving case and zero padding.
    Two actions with the same command in different sections therefore retain
    distinct identities.
    """

    catalogs = inventory["catalogs"]
    entries: list[dict[str, Any]] = []
    for key, row in catalogs.get("apis", {}).items():
        entries.append(
            {
                "kind": "api",
                "entry_key": key,
                "metadata": row,
                "provider": row.get("provider"),
            }
        )
    for key, row in catalogs.get("actions", {}).items():
        entries.append(
            {
                "kind": "action",
                "entry_key": key,
                "metadata": row,
                "provider": "reaper",
            }
        )
    # Provider rows describe the installed-provider surface.  A stock
    # inventory with no extension catalog has no provider surface to qualify;
    # when extensions are present, include the measured built-in provider
    # declaration as well as every extension catalog key.
    extensions = inventory["catalogs"].get("extensions", {})
    if extensions:
        for provider_id, row in provider_records(inventory).items():
            entries.append(
                {
                    "kind": "provider",
                    "entry_key": provider_id,
                    "metadata": row,
                    "provider": provider_id,
                }
            )
    entries.sort(key=lambda item: (item["kind"], item["entry_key"]))
    return entries


def load_required_contexts(path: Path | str | None = None) -> dict[str, Any]:
    path = Path(path) if path else DEFAULT_CONTEXTS
    data = load_json(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        fail(f"{path}: expected required-context data with schema_version 1")
    for field in ("default_contexts", "rules", "overrides"):
        if field not in data:
            fail(f"{path}: missing {field}")
    if not isinstance(data["default_contexts"], dict):
        fail(f"{path}: default_contexts must be an object")
    for kind, contexts in data["default_contexts"].items():
        if kind not in KINDS:
            fail(f"{path}: unknown default context kind {kind!r}")
        if not isinstance(contexts, list) or not contexts:
            fail(f"{path}: default contexts for {kind} must be a non-empty list")
        for context in contexts:
            if not isinstance(context, str) or not CONTEXT_RE.match(context):
                fail(f"{path}: invalid context name {context!r}")
    for section in ("rules", "overrides"):
        if not isinstance(data[section], list):
            fail(f"{path}: {section} must be a list")
    data["_path"] = str(Path(path).resolve())
    return data


def _matches_rule(rule: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    metadata = entry.get("metadata") or {}
    key = entry["entry_key"]
    checks = {
        "kind": entry["kind"],
        "entry_key": key,
        "provider": entry.get("provider"),
        "namespace": metadata.get("namespace"),
        "section_id": metadata.get("section_id"),
        "availability": metadata.get("availability"),
        "source": (metadata.get("provenance") or {}).get("source")
        if isinstance(metadata.get("provenance"), dict)
        else metadata.get("source"),
    }
    for field, actual in checks.items():
        if field not in rule:
            continue
        expected = rule[field]
        if isinstance(expected, list):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    if "provider_not" in rule and entry.get("provider") == rule["provider_not"]:
        return False
    if "key_prefix" in rule and not key.startswith(rule["key_prefix"]):
        return False
    if "key_regex" in rule:
        try:
            if re.search(rule["key_regex"], key) is None:
                return False
        except re.error as error:
            fail(f"invalid required-context key_regex: {error}")
    if "section_in" in rule and metadata.get("section_id") not in rule["section_in"]:
        return False
    if "section_not_in" in rule and metadata.get("section_id") in rule["section_not_in"]:
        return False
    return True


def resolve_contexts(
    entry: Mapping[str, Any],
    contexts_data: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Return ``(contexts, matched_rule_ids)`` for one entry."""

    defaults = contexts_data["default_contexts"].get(entry["kind"])
    if defaults is None:
        fail(f"required-context data has no defaults for kind {entry['kind']!r}")
    contexts = list(defaults)
    matched: list[str] = []
    for rule in contexts_data["rules"]:
        if _matches_rule(rule, entry):
            rule_id = rule.get("id")
            if not isinstance(rule_id, str) or not rule_id:
                fail("required-context rule is missing a string id")
            matched.append(rule_id)
            rule_contexts = rule.get("contexts")
            if not isinstance(rule_contexts, list) or not rule_contexts:
                fail(f"required-context rule {rule_id!r} has no contexts")
            if rule.get("replace"):
                contexts = list(rule_contexts)
            else:
                for context in rule_contexts:
                    if context not in contexts:
                        contexts.append(context)
    for override in contexts_data["overrides"]:
        if _matches_rule(override, entry):
            rule_id = override.get("id", "override")
            matched.append(rule_id)
            contexts = list(override["contexts"])
    for context in contexts:
        if not isinstance(context, str) or not CONTEXT_RE.match(context):
            fail(f"invalid context {context!r} for {entry['kind']} {entry['entry_key']}")
    if not contexts:
        fail(f"{entry['kind']} {entry['entry_key']} has an empty context denominator")
    return list(dict.fromkeys(contexts)), matched


def discover_release_entries(
    root: Path | str | None = None,
    release: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return tools, preferences/modes, workflows, compositions and transports.

    An explicit ``release`` mapping in the coverage source or in the
    required-context data wins.  Without one, published ``schemas/*-tools.json``
    files and the WF-01 table in ``docs/plans/artifacts-workflows.md`` are
    scanned deterministically.
    """

    root = Path(root or ROOT)
    release = dict(release or {})
    entries: list[dict[str, Any]] = []

    tools = release.get("tools")
    if tools is None:
        tools = []
        for schema in sorted((root / "schemas").glob("*-tools.json")):
            for tool in load_json(schema):
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    tools.append(tool["name"])
        tools = sorted(set(tools))
    for tool in tools:
        if isinstance(tool, str):
            entry = {"name": tool, "contexts": ["default"]}
        else:
            entry = dict(tool)
            if not entry.get("name"):
                fail("release tool entry has no name")
        entries.append(
            {
                "kind": "tool",
                "entry_key": entry["name"],
                "metadata": entry,
                "provider": "reaper",
            }
        )

    for preference in release.get("preferences", []):
        if isinstance(preference, str):
            preference = {"key": preference, "modes": ["read"]}
        key = preference.get("key")
        if not isinstance(key, str) or not key:
            fail("release preference entry has no key")
        modes = preference.get("modes") or ["read"]
        if not isinstance(modes, list) or not modes:
            fail(f"preference {key} has no modes")
        for mode in modes:
            if not isinstance(mode, str) or not mode:
                fail(f"preference {key} has an invalid mode")
            entries.append(
                {
                    "kind": "preference",
                    "entry_key": f"{key}/{mode}",
                    "metadata": {**preference, "key": key, "mode": mode},
                    "provider": "reaper",
                }
            )

    workflows = release.get("workflows")
    if workflows is None:
        workflows = []
        plan = root / "docs" / "plans" / "artifacts-workflows.md"
        if plan.is_file():
            workflows = sorted(set(re.findall(r"WF\.[A-Z]+\.[0-9]{2}", plan.read_text(encoding="utf-8"))))
    for workflow in workflows:
        case_id = workflow if isinstance(workflow, str) else workflow.get("case_id")
        if not isinstance(case_id, str) or not case_id:
            fail("release workflow entry has no case_id")
        metadata = {"case_id": case_id} if isinstance(workflow, str) else dict(workflow)
        entries.append(
            {
                "kind": "workflow",
                "entry_key": case_id,
                "metadata": metadata,
                "provider": "reaper",
            }
        )

    for scenario in release.get("composition", []):
        scenario_id = scenario if isinstance(scenario, str) else scenario.get("id")
        if not isinstance(scenario_id, str) or not scenario_id:
            fail("release composition entry has no id")
        metadata = {"id": scenario_id} if isinstance(scenario, str) else dict(scenario)
        entries.append(
            {
                "kind": "composition",
                "entry_key": scenario_id,
                "metadata": metadata,
                "provider": "reaper",
            }
        )

    for transport in release.get("transports", []):
        transport_id = transport if isinstance(transport, str) else transport.get("id")
        if not isinstance(transport_id, str) or not transport_id:
            fail("release transport entry has no id")
        metadata = {"id": transport_id} if isinstance(transport, str) else dict(transport)
        entries.append(
            {
                "kind": "transport",
                "entry_key": transport_id,
                "metadata": metadata,
                "provider": "reaper",
            }
        )

    entries.sort(key=lambda item: (item["kind"], item["entry_key"]))
    identities = [(item["kind"], item["entry_key"]) for item in entries]
    if len(identities) != len(set(identities)):
        fail("release inventory contains duplicate kind/entry_key identities")
    return entries


def build_denominator(
    profile: Mapping[str, Any],
    inventory: Mapping[str, Any],
    contexts_data: Mapping[str, Any],
    release_entries: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build the complete untested per-context denominator.

    Each output row already has its dependency fingerprint.  Observations are
    merged later by :func:`build_capability_rows`.
    """

    entries = list(inventory_entries(inventory))
    if release_entries:
        existing = {(item["kind"], item["entry_key"]) for item in entries}
        for item in release_entries:
            identity = (item["kind"], item["entry_key"])
            if identity in existing:
                fail(f"release inventory duplicates inventory identity {identity!r}")
            entries.append(dict(item))
            existing.add(identity)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in sorted(entries, key=lambda item: (item["kind"], item["entry_key"])):
        contexts, rule_ids = resolve_contexts(entry, contexts_data)
        for context in sorted(contexts):
            identity = (entry["kind"], entry["entry_key"], context)
            if identity in seen:
                fail(f"duplicate capability key {identity!r}")
            seen.add(identity)
            rows.append(
                {
                    "schema_version": 1,
                    "profile_id": profile["profile_id"],
                    "inventory_revision": profile["inventory_revision"],
                    "kind": entry["kind"],
                    "entry_key": entry["entry_key"],
                    "context": context,
                    "dependencies_sha256": dependency_fingerprint(
                        profile, inventory, entry, context, contexts_data, rule_ids
                    ),
                    "route": "none",
                    "status": "untested",
                    "reason": "In scope and awaiting execution.",
                    "prerequisites": [],
                    "readbacks": [],
                }
            )
    rows.sort(key=capability_sort_key)
    return rows


def capability_sort_key(row: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(row.get("profile_id", "")),
        str(row.get("inventory_revision", "")),
        str(row.get("kind", "")),
        str(row.get("entry_key", "")),
        str(row.get("context", "")),
    )


def _provider_fingerprint_inputs(
    profile: Mapping[str, Any],
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    provider_ids: set[str] = set()
    if entry["kind"] == "provider":
        provider_ids.add(entry["entry_key"])
    elif entry.get("provider"):
        provider_ids.add(entry["provider"])
    if not provider_ids:
        provider_ids.add("reaper")
    by_id = {item["id"]: item for item in profile.get("providers", [])}
    result: dict[str, Any] = {}
    for provider_id in sorted(provider_ids):
        record = by_id.get(provider_id)
        result[provider_id] = (
            None
            if record is None
            else {
                "version": record.get("version"),
                "availability": record.get("availability"),
                "fingerprint": record.get("fingerprint"),
            }
        )
    return result


def dependency_fingerprint(
    profile: Mapping[str, Any],
    inventory: Mapping[str, Any],
    entry: Mapping[str, Any],
    context: str,
    contexts_data: Mapping[str, Any],
    matched_rule_ids: Sequence[str] | None = None,
) -> str:
    """Fingerprint every dependency that can invalidate an observation."""

    metadata = entry.get("metadata") or {}
    declaration = {
        "kind": entry["kind"],
        "entry_key": entry["entry_key"],
        "provider": entry.get("provider"),
        "metadata": metadata,
    }
    contexts, rule_ids = resolve_contexts(entry, contexts_data)
    if matched_rule_ids is not None:
        rule_ids = list(matched_rule_ids)
    context_config = {
        "schema_version": contexts_data.get("schema_version"),
        "context": context,
        "contexts": contexts,
        "rules": rule_ids,
        "release": contexts_data.get("release"),
    }
    payload = {
        "schema_version": 1,
        "target": profile["target"],
        "kind": entry["kind"],
        "entry_key": entry["entry_key"],
        "context": context,
        "declaration_sha256": sha256_value(declaration),
        "provider_build": inventory["inventory"]["reaper_build"],
        "provider_fingerprints": _provider_fingerprint_inputs(profile, entry),
        "context_config_sha256": sha256_value(context_config),
        "fixture_bundle_sha256": profile["fixture_bundle"]["sha256"],
        "source_identity": profile.get("source_identity"),
        "implementation_version": profile["bridge_version"],
    }
    return sha256_value(payload)


def profile_seed(profile: Mapping[str, Any]) -> dict[str, Any]:
    seed = {
        "target": profile["target"],
        "os_version": profile["os_version"],
        "reaper_build": profile["reaper_build"],
        "lua_version": profile["lua_version"],
        "bridge_version": profile["bridge_version"],
        "commit": profile["commit"],
        "inventory_sha256": profile["inventory"]["sha256"],
        "fixture_bundle_sha256": profile["fixture_bundle"]["sha256"],
    }
    if "build" in profile:
        seed["build"] = {
            "identity": profile["source_identity"],
            "profile_kind": profile["profile_kind"],
            "provider_fingerprints": {
                item["id"]: item["fingerprint"] for item in profile["providers"]
            },
        }
    return seed


def compute_profile_id(seed: Mapping[str, Any]) -> str:
    values = []
    for field in PROFILE_ID_FIELDS:
        if field not in seed:
            fail(f"profile identity seed is missing {field}")
        values.append(seed[field])
    if "build" in seed:
        values.append(seed["build"])
    return sha256_bytes(canonical_json_bytes(values))


def validate_source_identity(identity: Mapping[str, Any], *, target: str | None = None) -> None:
    """Validate the confirmed C build/source identity ABI."""

    if not isinstance(identity, Mapping):
        fail("source_identity must be an object")
    expected_fields = {"kind", "sha256", "base_commit", "dirty", "binary_sha256"}
    if set(identity) != expected_fields:
        fail(f"source_identity fields must be {sorted(expected_fields)}")
    if identity["kind"] != "git-worktree-sha256-v2":
        fail("source_identity.kind is not git-worktree-sha256-v2")
    for field in ("sha256", "binary_sha256"):
        value = identity[field]
        if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
            fail(f"source_identity.{field} must be 64 lowercase hex characters")
    base_commit = identity["base_commit"]
    if base_commit is not None and (
        not isinstance(base_commit, str) or not re.fullmatch(r"[a-f0-9]{40}", base_commit)
    ):
        fail("source_identity.base_commit must be null or 40 lowercase hex characters")
    if not isinstance(identity["dirty"], bool):
        fail("source_identity.dirty must be boolean")
    if identity["dirty"] is False and base_commit is None:
        fail("a clean source identity requires an explicit base commit")
    if target is not None and target not in TARGETS:
        fail(f"unknown qualification target {target!r}")


BUILD_FIELDS = {"schema_version", "version", "target", "source", "binary_sha256"}


def profile_source_identity(
    build_record: Mapping[str, Any], *, target: str, version: str, commit: str | None = None,
) -> dict[str, Any]:
    """Derive the flat profile identity from a validated executable build record."""
    if not isinstance(build_record, Mapping) or set(build_record) != BUILD_FIELDS:
        fail(f"executable build record fields must be {sorted(BUILD_FIELDS)}")
    if type(build_record["schema_version"]) is not int or build_record["schema_version"] != 1:
        fail("unsupported executable build record schema")
    if build_record["target"] != target or target not in TARGETS:
        fail("executable build record target mismatch")
    if not isinstance(version, str) or not version or build_record["version"] != version:
        fail("executable build record version mismatch")
    source = build_record["source"]
    if not isinstance(source, Mapping) or set(source) != {"kind", "sha256", "base_commit", "dirty"}:
        fail("executable build record has invalid source fields")
    identity = {**source, "binary_sha256": build_record["binary_sha256"]}
    validate_source_identity(identity, target=target)
    if commit is not None and identity["base_commit"] != commit:
        fail("executable build record base commit does not match the capture commit")
    return identity


def executable_build_record(
    binary: Path | str, *, target: str | None = None, version: str | None = None,
) -> dict[str, Any]:
    """Read the packager's embedded identity and hash the same executable bytes."""
    spec = importlib.util.spec_from_file_location("qualification_packager", ROOT / "scripts/package-bridge.py")
    packager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packager)
    data = read_bytes(Path(binary))
    try:
        identity = packager.extract_build_identity(data, expected_version=version, expected_target=target)
    except packager.PackageError as error:
        fail(str(error))
    return {**identity, "binary_sha256": sha256_bytes(data)}


def inventory_target(inventory: Mapping[str, Any]) -> str:
    metadata = inventory["inventory"]
    os_name = metadata["platform"].lower()
    build_platform = metadata["reaper_build"].partition("/")[2].lower()
    families = (
        ("linux", "linux"), ("osx", "macos"), ("mac", "macos"), ("win", "windows"),
    )
    family = next((name for text in (os_name, build_platform)
                   for token, name in families if token in text), None)
    for target, facts in TARGET_FAMILY.items():
        if facts == (family, metadata.get("architecture")):
            return target
    fail(f"no named target for inventory platform {os_name!r}, architecture {metadata.get('architecture')!r}")


def provider_file_fingerprint(files: Sequence[Mapping[str, Any]]) -> str:
    digests = sorted(reference["sha256"] for reference in files)
    return digests[0] if len(digests) == 1 else sha256_value(digests)


def provider_capture_filename(name: str) -> str:
    if len(name) <= 128 and "/" not in name and FILE_PATH_RE.fullmatch(name):
        return name
    return f"file-{sha256_bytes(name.encode('utf-8'))}"


def make_profile(
    *,
    target: str,
    os_version: str,
    reaper_build: str,
    lua_version: str,
    bridge_version: str,
    commit: str,
    profile_kind: str,
    captured_utc: str,
    inventory_revision: str,
    inventory: Mapping[str, Any],
    fixture_bundle: Mapping[str, Any],
    providers: Sequence[Mapping[str, Any]],
    source_identity: Mapping[str, Any] | None = None,
    build: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if target not in TARGETS:
        fail(f"unknown qualification target {target!r}")
    if profile_kind not in ("stock", "extensions", "custom"):
        fail(f"unknown profile kind {profile_kind!r}")
    if not re.fullmatch(r"[a-f0-9]{40}", commit or ""):
        fail("profile commit must be a full lowercase Git commit")
    parse_utc(captured_utc, "profile captured_utc")
    family, arch = TARGET_FAMILY[target]
    profile: dict[str, Any] = {
        "schema_version": 1,
        "profile_id": "",
        "target": target,
        "os_version": os_version,
        "reaper_build": reaper_build,
        "lua_version": lua_version,
        "bridge_version": bridge_version,
        "commit": commit,
        "profile_kind": profile_kind,
        "captured_utc": captured_utc,
        "inventory_revision": inventory_revision,
        "inventory": dict(inventory),
        "providers": [dict(item) for item in providers],
        "fixture_bundle": dict(fixture_bundle),
        "os_family": family,
        "native_arch": arch,
    }
    if source_identity is not None:
        validate_source_identity(source_identity, target=target)
        profile["source_identity"] = dict(source_identity)
    if build is not None:
        if source_identity is None:
            fail("an executable build reference requires a flat source_identity")
        profile["build"] = dict(build)
    profile["profile_id"] = compute_profile_id(profile_seed(profile))
    return profile


def validate_profile(profile: Mapping[str, Any], bundle_root: Path | None = None) -> None:
    validate_planned(profile, PLANNED / "evidence" / "profile.schema.json")
    seed = profile_seed(profile)
    expected_id = compute_profile_id(seed)
    if profile["profile_id"] != expected_id:
        fail(
            f"profile_id mismatch: record says {profile['profile_id']}, "
            f"computed {expected_id}"
        )
    if "source_identity" in profile:
        validate_source_identity(profile["source_identity"], target=profile["target"])
    if bundle_root is not None:
        verify_file(bundle_root, profile["inventory"], "profile inventory")
        verify_file(bundle_root, profile["fixture_bundle"], "profile fixture bundle")
        for provider in profile["providers"]:
            files = provider.get("files", [])
            for reference in files:
                verify_file(bundle_root, reference, f"provider {provider['id']} binary")
            if files and (provider["availability"] == "absent"
                          or provider["fingerprint"] != provider_file_fingerprint(files)):
                fail(f"provider {provider['id']} file/fingerprint mismatch")
        if "build" in profile:
            data = verify_file(bundle_root, profile["build"], "profile executable build")
            record = loads_strict(data.decode("utf-8"), profile["build"]["path"])
            identity = profile_source_identity(
                record, target=profile["target"], version=profile["bridge_version"], commit=profile["commit"]
            )
            if identity != profile["source_identity"]:
                fail("profile executable build does not match the flat source identity")


def validate_profile_inventory(profile: Mapping[str, Any], inventory: Mapping[str, Any]) -> None:
    metadata = inventory["inventory"]
    if metadata["revision"] != profile["inventory_revision"]:
        fail(f"profile {profile['profile_id']}: inventory revision mismatch")
    if "build" not in profile:
        return
    if inventory_target(inventory) != profile["target"]:
        fail("captured inventory is filed under the wrong target")
    for field in ("reaper_build", "lua_version", "bridge_version"):
        if profile[field] != metadata[field]:
            fail(f"profile {field} does not match the captured inventory")
    captured = {item["id"]: (item["availability"], item["version"])
                for item in inventory["qualification"]["providers"]}
    published = {item["id"]: (item["availability"], item["version"]) for item in profile["providers"]}
    if captured != published or len(published) != len(profile["providers"]):
        fail("profile providers do not match the captured inventory")
    provider_records = {item["id"]: item for item in inventory["qualification"]["providers"]}
    for provider in profile["providers"]:
        record = provider_records[provider["id"]]
        observed_files = sorted(provider_capture_filename(Path(item.removeprefix("file:")).name)
                                for item in record["evidence"] if item.startswith("file:"))
        published_files = sorted(Path(item["path"]).name for item in provider.get("files", []))
        if observed_files != published_files:
            fail(f"provider {provider['id']} files differ from the captured inventory evidence")
        if not observed_files and provider["fingerprint"] != sha256_value(record):
            fail(f"provider {provider['id']} declaration fingerprint differs from the captured inventory")
    if profile["profile_kind"] != inventory_profile_kind(inventory):
        fail("profile kind does not match the captured inventory providers")


def inventory_profile_kind(inventory: Mapping[str, Any]) -> str:
    for item in inventory["qualification"]["providers"]:
        if item["id"] not in ("reaper", "unknown", "custom-actions") and item["availability"] in (
            "runtime_export", "installed_only",
        ):
            return "extensions"
    if any(item["availability"] == "manifest_only" for item in inventory["qualification"]["providers"]):
        return "custom"
    return "stock"


# ---------------------------------------------------------------------------
# Capability rows: validation, independent evidence and reopening


def row_identity(row: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        row.get("profile_id", ""),
        row.get("inventory_revision", ""),
        row.get("kind", ""),
        row.get("entry_key", ""),
        row.get("context", ""),
    )


def row_digest(row: Mapping[str, Any]) -> str:
    return sha256_value(row)


def iter_observation_rows(path: Path) -> Iterator[dict[str, Any]]:
    path = Path(path)
    raw = read_bytes(path)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        fail(f"{path}: not UTF-8: {error}")
    if path.suffix == ".jsonl":
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            value = loads_strict(line, f"{path}:{number}")
            if not isinstance(value, dict):
                fail(f"{path}:{number}: capability row must be an object")
            yield value
        return
    value = loads_strict(text, str(path))
    if isinstance(value, list):
        rows = value
    elif isinstance(value, dict) and isinstance(value.get("rows"), list):
        rows = value["rows"]
    elif isinstance(value, dict):
        rows = [value]
    else:
        fail(f"{path}: expected a row, an array or an object with rows")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            fail(f"{path}: row {index} is not an object")
        yield row


def load_observation_rows(paths: Sequence[Path | str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        rows.extend(iter_observation_rows(Path(path)))
    return rows


def _validate_readback(
    readback: Mapping[str, Any],
    bundle_root: Path | None,
    label: str,
    workflow_case: str | None = None,
) -> None:
    if bundle_root is not None:
        verify_file(bundle_root, readback["procedure"], f"{label} procedure")
        verify_file(bundle_root, readback["log"], f"{label} log")
    parse_utc(readback["observed_utc"], f"{label} observed_utc")
    if readback["method"] == "client_transcript":
        fail(f"{label}: a client/tool transcript is not an independent native readback")
    if not readback["expected"].strip() or not readback["observed"].strip():
        fail(f"{label}: empty expected or observed value")
    if "tolerance" in readback:
        matches = workflow_readback_matches(
            loads_strict(readback["expected"], label), loads_strict(readback["observed"], label),
            readback["tolerance"], case_id=workflow_case,
        )
    else:
        matches = readback["expected"] == readback["observed"]
    if not matches:
        fail(
            f"{label}: passed observation expected {readback['expected']!r} "
            f"but independently observed {readback['observed']!r}"
        )


def validate_capability_row(
    row: Mapping[str, Any],
    profile: Mapping[str, Any],
    expected: Mapping[str, Mapping[str, Any]] | None = None,
    bundle_root: Path | None = None,
    *,
    schema_validator: SchemaValidator | None = None,
) -> None:
    if schema_validator is None:
        validate_planned(row, PLANNED / "evidence" / "capability.schema.json")
    else:
        schema_validator.validate(row)
    if row["profile_id"] != profile["profile_id"]:
        fail(
            f"row inherits observation from another profile: {row['profile_id']!r} "
            f"!= {profile['profile_id']!r}"
        )
    if row["inventory_revision"] != profile["inventory_revision"]:
        fail("row inventory revision does not match its profile")
    if expected is not None:
        identity = (row["kind"], row["entry_key"], row["context"])
        if identity not in expected:
            fail(f"row is not an expected inventory/tool/workflow key/context: {identity!r}")
        expected_row = expected[identity]
        expected_dependency = expected_row.get("dependencies_sha256")
        if expected_dependency is not None and row["dependencies_sha256"] != expected_dependency:
            fail(
                f"row dependency fingerprint does not match the recomputed expected "
                f"dependencies for {identity!r}"
            )
    status = row["status"]
    if status == "passed":
        if row["route"] == "none":
            fail("passed row has no route")
        if not row["readbacks"]:
            fail("passed row has no independent readback")
        if any(item["availability"] != "present" for item in row["prerequisites"]):
            fail("passed row has a missing or unknown prerequisite")
        for index, readback in enumerate(row["readbacks"]):
            _validate_readback(readback, bundle_root, f"passed row readback {index}",
                               row["entry_key"] if row["kind"] == "workflow" else None)
    elif status == "failed":
        if not row["readbacks"]:
            fail("failed row has no retained attempt transcript")
        for index, readback in enumerate(row["readbacks"]):
            if bundle_root is not None:
                verify_file(bundle_root, readback["procedure"], f"failed row procedure {index}")
                verify_file(bundle_root, readback["log"], f"failed row log {index}")
            parse_utc(readback["observed_utc"], f"failed row observed_utc {index}")
    elif status == "blocked":
        if not any(item["availability"] in ("missing", "unknown") for item in row["prerequisites"]):
            fail("blocked row has no missing or unknown prerequisite")
    elif status == "reopened":
        if "supersedes_sha256" not in row:
            fail("reopened row has no previous record digest")
    if not row["reason"].strip():
        fail("capability row has an empty reason")


def _row_index(rows: Iterable[Mapping[str, Any]], *, label: str) -> dict[tuple[str, str, str], dict[str, Any]]:
    result: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        identity = (row["kind"], row["entry_key"], row["context"])
        if identity in result:
            fail(f"{label}: duplicate capability key {identity!r}")
        result[identity] = dict(row)
    return result


_PREREQUISITE_KINDS = {
    "os",
    "host",
    "provider",
    "audio_device",
    "midi_device",
    "ui",
    "human",
    "native_extension",
    "plugin",
    "fixture",
    "client",
}


def _normalize_observation_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Accept the historical harness ``(kind,id)`` prerequisite tuple.

    Older native harness helpers emitted a provider prerequisite as
    ``id="provider", kind=<provider-id>``.  Only the unambiguous case where
    the ``id`` is a valid capability prerequisite kind is swapped; every other
    unknown kind still fails schema validation.
    """

    result = dict(row)
    prerequisites = []
    for item in row.get("prerequisites", []):
        prerequisite = dict(item)
        if (
            prerequisite.get("kind") not in _PREREQUISITE_KINDS
            and prerequisite.get("id") in _PREREQUISITE_KINDS
        ):
            prerequisite["id"], prerequisite["kind"] = (
                prerequisite["kind"],
                prerequisite["id"],
            )
        prerequisites.append(prerequisite)
    result["prerequisites"] = prerequisites
    return result


def _reopened_row(
    expected_row: Mapping[str, Any],
    previous: Mapping[str, Any],
    reason: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "profile_id": expected_row["profile_id"],
        "inventory_revision": expected_row["inventory_revision"],
        "kind": expected_row["kind"],
        "entry_key": expected_row["entry_key"],
        "context": expected_row["context"],
        "dependencies_sha256": expected_row["dependencies_sha256"],
        "route": "none",
        "status": "reopened",
        "reason": reason,
        "prerequisites": [],
        "readbacks": [],
        "supersedes_sha256": row_digest(previous),
    }


def build_capability_rows(
    profile: Mapping[str, Any],
    expected_rows: Sequence[Mapping[str, Any]],
    observed_rows: Sequence[Mapping[str, Any]] = (),
    previous_rows: Sequence[Mapping[str, Any]] = (),
    *,
    bundle_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Merge observations and previous records into the exact denominator.

    A row is carried forward only for the same immutable profile, the same
    inventory revision and an identical dependency fingerprint.  A changed
    dependency reopens exactly that context and attaches the previous row
    digest.  An observation inherited from another profile, an unknown key, a
    duplicate key or a stale dependency is rejected.
    """

    expected = _row_index(expected_rows, label="expected denominator")
    observed = _row_index(observed_rows, label="observations")
    previous = _row_index(previous_rows, label="previous bundle")
    unknown = set(observed) - set(expected)
    if unknown:
        fail(f"observation contains unknown inventory/tool keys or contexts: {sorted(unknown)!r}")
    result: list[dict[str, Any]] = []
    for identity in sorted(expected):
        expected_row = expected[identity]
        observed_row = observed.get(identity)
        previous_row = previous.get(identity)
        current_fingerprint = expected_row["dependencies_sha256"]
        if observed_row is not None:
            observed_row = _normalize_observation_row(observed_row)
            if observed_row["profile_id"] != profile["profile_id"]:
                fail(
                    f"observation {identity!r} belongs to profile "
                    f"{observed_row['profile_id']!r}, not {profile['profile_id']!r}"
                )
            if observed_row["inventory_revision"] != profile["inventory_revision"]:
                fail(f"observation {identity!r} belongs to another inventory revision")
            if observed_row["dependencies_sha256"] != current_fingerprint:
                if previous_row is not None and observed_row["dependencies_sha256"] == previous_row.get(
                    "dependencies_sha256"
                ):
                    result.append(
                        _reopened_row(
                            expected_row,
                            previous_row,
                            "Dependency changed; the supplied observation was stale and was not reused.",
                        )
                    )
                    continue
                fail(f"observation {identity!r} has a stale dependency fingerprint")
            row = dict(observed_row)
            validate_capability_row(row, profile, expected, bundle_root)
            result.append(row)
            continue
        if previous_row is not None:
            same_profile = (
                previous_row.get("profile_id") == profile["profile_id"]
                and previous_row.get("inventory_revision") == profile["inventory_revision"]
            )
            same_dependency = previous_row.get("dependencies_sha256") == current_fingerprint
            if same_profile and same_dependency:
                row = dict(previous_row)
                # The previous bundle owns its evidence files.  Validate the
                # row shape here; the caller copies and re-verifies those file
                # references from the previous bundle root before publishing.
                validate_capability_row(row, profile, expected, None)
                result.append(row)
            else:
                changed = "profile/inventory" if not same_profile else "dependency"
                result.append(
                    _reopened_row(
                        expected_row,
                        previous_row,
                        f"{changed.capitalize()} changed; previous evidence is stale and remains "
                        f"in its immutable bundle.",
                    )
                )
            continue
        result.append(dict(expected_row))
    missing_contexts = set(expected) - {
        (row["kind"], row["entry_key"], row["context"]) for row in result
    }
    if missing_contexts:
        fail(f"denominator contexts missing from output: {sorted(missing_contexts)!r}")
    result.sort(key=capability_sort_key)
    return result


def removed_entries(
    expected_rows: Sequence[Mapping[str, Any]],
    previous_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    current = {(row["kind"], row["entry_key"], row["context"]) for row in expected_rows}
    removed = []
    seen = set()
    for row in previous_rows:
        identity = (row["kind"], row["entry_key"], row["context"])
        if identity not in current and identity not in seen:
            seen.add(identity)
            removed.append(
                {
                    "kind": row["kind"],
                    "entry_key": row["entry_key"],
                    "context": row["context"],
                    "previous_status": row["status"],
                    "previous_sha256": row_digest(row),
                }
            )
    removed.sort(key=lambda item: (item["kind"], item["entry_key"], item["context"]))
    return removed


def collection_gaps(inventory: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Describe unenumerable/opaque module surfaces with their known boundary."""

    counts: dict[str, int] = {}
    for row in inventory["catalogs"].get("apis", {}).values():
        provenance = row.get("provenance")
        if isinstance(provenance, dict) and provenance.get("source") == "module_manifest":
            provider = row.get("provider")
            if isinstance(provider, str) and provider:
                counts[provider] = counts.get(provider, 0) + 1
    gaps = [
        {
            "id": f"opaque-module:{provider}",
            "kind": "opaque_module",
            "provider": provider,
            "reason": "Module manifest declarations describe an opaque surface; only the listed API boundary is enumerable.",
            "api_count": count,
        }
        for provider, count in sorted(counts.items())
    ]
    return gaps


def profile_report(
    profile: Mapping[str, Any],
    expected_rows: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    inventory_checked: bool = True,
    opaque_gaps: Sequence[Mapping[str, Any]] = (),
    discovered_entries: int | None = None,
) -> dict[str, Any]:
    counts = {status: 0 for status in STATUSES}
    for row in rows:
        counts[row["status"]] += 1
    expected_entries = len({(row["kind"], row["entry_key"]) for row in expected_rows})
    if discovered_entries is None:
        discovered_entries = len(
            {
                (row["kind"], row["entry_key"])
                for row in rows
                if row["route"] != "none"
            }
        )
    route_reachable = sum(1 for row in rows if row["route"] != "none")
    required_contexts = len(expected_rows)
    manual_dates = sorted(
        {
            readback["observed_utc"]
            for row in rows
            for readback in row["readbacks"]
            if readback["method"] in ("ui_observation", "hardware_measurement")
        }
    )
    composition_rows = [row for row in rows if row["kind"] == "composition"]
    complete_reachability = required_contexts > 0 and route_reachable == required_contexts
    verified = bool(
        required_contexts
        and counts["passed"] == required_contexts
        and counts["failed"] == 0
        and counts["blocked"] == 0
        and counts["untested"] == 0
        and counts["unsupported"] == 0
        and counts["reopened"] == 0
        and complete_reachability
        and inventory_checked
        and not opaque_gaps
    )
    ratio = counts["passed"] / required_contexts if required_contexts else None
    return {
        "profile_id": profile["profile_id"],
        "inventory_revision": profile["inventory_revision"],
        "counts": counts,
        "expected_entries": expected_entries,
        "expected_contexts": required_contexts,
        "discovered_entries": discovered_entries,
        "opaque_gaps": len(opaque_gaps),
        "route_reachable": route_reachable,
        "required_contexts": required_contexts,
        "passed_ratio": ratio,
        "inventory_checked": bool(inventory_checked),
        "complete_reachability": complete_reachability,
        "manual_dates_utc": manual_dates,
        "composition": {
            "required_scenarios": len(composition_rows),
            "passed_scenarios": sum(1 for row in composition_rows if row["status"] == "passed"),
        },
        "coverage": "verified" if verified else "partial",
    }


def discovery_from_tool_log(
    expected_rows: Sequence[Mapping[str, Any]],
    path: Path,
) -> set[tuple[str, str]]:
    """Read a tool-call log without turning it into native evidence.

    A tool log may prove that a route was discovered, but it contains no
    independent readback.  This helper only returns discovered entry
    identities; callers must still require capability rows for a pass.
    """

    discovered: set[tuple[str, str]] = set()
    expected = {(row["kind"], row["entry_key"]) for row in expected_rows}
    for line in read_bytes(path).decode("utf-8").splitlines():
        if not line.strip():
            continue
        value = loads_strict(line, str(path))
        if not isinstance(value, dict):
            fail(f"{path}: tool-call log line is not an object")
        name = value.get("tool")
        if isinstance(name, str) and ("tool", name) in expected:
            discovered.add(("tool", name))
    return discovered


def _native_run_validate(
    run: Mapping[str, Any],
    bundle_root: Path | None,
    *,
    schema: Path = PLANNED / "evidence" / "native-run.schema.json",
) -> None:
    validate_planned(run, schema)
    if bundle_root is not None:
        for reference in native_run_references(run):
            verify_file(bundle_root, reference, "native-run evidence")
    if "build_identity" in run:
        profile_source_identity(
            run["build_identity"], target=run["target"], version=run["build_identity"]["version"],
        )
    if (run.get("attempt") == "restart") != ("previous_run_id" in run):
        fail(f"native run {run['run_id']}: a restart must name its first attempt")
    events = run["events"]
    previous = -1
    for index, event in enumerate(events):
        if event["elapsed_ms"] < previous:
            fail(f"native run {run['run_id']}: event {index} moves backwards in time")
        previous = event["elapsed_ms"]
    if events and events[0]["elapsed_ms"] != 0:
        fail(f"native run {run['run_id']}: first event must start at zero elapsed milliseconds")
    if events[-1]["phase"] != run["last_phase"]:
        fail(f"native run {run['run_id']}: last_phase is not the last recorded phase")
    if "build_identity" in run and run["profile_id"] is not None and not any(
        event["phase"] == "mcp_ready" for event in events
    ):
        fail(f"native run {run['run_id']}: binding an inventory requires a ready MCP instance")
    if run["state"] == "passed":
        if run["cleanup"] != "confirmed":
            fail(f"native run {run['run_id']}: a pass requires confirmed cleanup")
        if run["last_phase"] != "cleanup":
            fail(f"native run {run['run_id']}: a pass must reach cleanup")
        if not run.get("profile_id"):
            fail(f"native run {run['run_id']}: a pass requires a named profile")


def native_run_references(run: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    references = [run["budgets"], run["log"], *run.get("artifacts", [])]
    if "load_report" in run:
        references.append(run["load_report"])
    return references


def load_native_runs(paths: Sequence[Path | str], bundle_root: Path | None = None) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for path in paths:
        value = load_json(Path(path))
        values = value if isinstance(value, list) else value.get("runs", [value]) if isinstance(value, dict) else None
        if not isinstance(values, list):
            fail(f"{path}: expected a native-run record, array or object with runs")
        for index, run in enumerate(values):
            if not isinstance(run, dict):
                fail(f"{path}: native run {index} is not an object")
            _native_run_validate(run, bundle_root)
            runs.append(run)
    return runs


_WORKFLOW_PREREQUISITE_KINDS = {
    "host": "host",
    "audio_device": "audio_device",
    "midi_device": "midi_device",
    "plugin": "plugin",
    "extension": "native_extension",
    "window": "ui",
    "focus": "ui",
    "human": "human",
    "controller": "human",
    "sdk": "native_extension",
    "isolation": "fixture",
}


def _workflow_prerequisite_id(name: str) -> str:
    identifier = re.sub(r"[^A-Za-z0-9_.:/-]+", "-", name).strip("-")
    if not identifier or not re.match(r"^[A-Za-z0-9]", identifier):
        identifier = "prerequisite-" + identifier
    return identifier[:160]


def _workflow_prerequisites(observation: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": _workflow_prerequisite_id(item["name"]),
            "kind": _WORKFLOW_PREREQUISITE_KINDS[item["kind"]],
            "detail": item["detail"],
            "availability": "present" if item["state"] == "observed" else item["state"],
        }
        for item in observation["prerequisites"]
    ]


def _workflow_readback_text(value: Any, label: str) -> str:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    if not text or len(text) > 2048:
        fail(f"{label}: expected/observed value is empty or exceeds 2048 characters")
    return text


def workflow_readback_matches(expected: Any, observed: Any, tolerance=None, *, case_id=None) -> bool:
    if tolerance is None:
        return canonical_json_bytes(expected) == canonical_json_bytes(observed)
    if not isinstance(tolerance, dict) or set(tolerance) != {"zero_crossings"}:
        fail("workflow readback tolerance must declare the WAV zero_crossings absolute tolerance")
    limit = tolerance["zero_crossings"]
    if (case_id not in (None, "WF.AUDIO.01") or type(limit) not in (int, float)
            or not 0 <= limit <= 1 or not isinstance(expected, dict) or not isinstance(observed, dict)
            or "zero_crossings" not in expected or "zero_crossings" not in observed):
        fail("zero_crossings tolerance is only defined for the WAV crossing count, up to 1 crossing")
    expected_count, observed_count = expected["zero_crossings"], observed["zero_crossings"]
    if type(expected_count) is not int or type(observed_count) is not int:
        fail("WAV crossing counts must be integers")
    return abs(expected_count - observed_count) <= limit and canonical_json_bytes(
        {key: value for key, value in expected.items() if key != "zero_crossings"}
    ) == canonical_json_bytes({key: value for key, value in observed.items() if key != "zero_crossings"})


def artifact_reference(bundle_root: Path, item: Mapping[str, Any], label: str) -> dict[str, Any]:
    """Verify a capture-side path/digest, adding its verified byte count if omitted."""
    if not isinstance(item, Mapping) or not {"path", "sha256"} <= set(item):
        fail(f"{label}: expected a path and SHA-256 reference")
    reference = {key: item[key] for key in ("path", "bytes", "sha256") if key in item}
    if "bytes" not in reference:
        reference["bytes"] = safe_resolve(bundle_root, reference["path"], label).stat().st_size
    verify_file(bundle_root, reference, label)
    return reference


def _workflow_evidence_readbacks(
    observation: Mapping[str, Any],
    bundle_root: Path,
) -> list[dict[str, Any]]:
    """Read explicit expected/observed oracle pairs from referenced evidence files.

    The harness writes evidence files as JSON.  A passed or failed card must
    contain at least one object with non-empty ``expected``/``observed``,
    ``independent: true`` and an independent ``source``.  Narrative strings in
    the card are never copied into both sides.
    """

    readbacks: list[dict[str, Any]] = []
    method = (
        "ui_observation"
        if observation["route"] in ("manual", "native_probe")
        else "host_probe"
    )
    observed_utc = datetime.fromtimestamp(
        observation["observed_unix_ms"] / 1000, timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    for index, item in enumerate(observation["evidence"]):
        label = f"workflow observation {observation['case_id']} evidence {index}"
        reference = artifact_reference(bundle_root, item, label)
        payload = verify_file(bundle_root, reference, label)
        try:
            document = loads_strict(payload.decode("utf-8"), item["path"])
        except (UnicodeDecodeError, QualificationError):
            fail(
                f"workflow observation {observation['case_id']} evidence {index}: "
                "structured readback evidence must be UTF-8 JSON"
            )
        if not isinstance(document, dict):
            continue
        expected = document.get("expected")
        observed = document.get("observed")
        source = document.get("source")
        independent = document.get("independent")
        if expected is None or observed is None:
            continue
        if independent is not True:
            fail(
                f"workflow observation {observation['case_id']} evidence {index}: "
                "readback is not marked independent"
            )
        if not isinstance(source, str) or not source.strip():
            fail(
                f"workflow observation {observation['case_id']} evidence {index}: "
                "readback has no independent oracle source"
            )
        expected_text = _workflow_readback_text(expected, f"workflow evidence {index} expected")
        observed_text = _workflow_readback_text(observed, f"workflow evidence {index} observed")
        tolerance = document.get("tolerance")
        matches = workflow_readback_matches(expected, observed, tolerance, case_id=observation["case_id"])
        if observation["status"] == "passed" and not matches:
            fail(
                f"workflow observation {observation['case_id']} evidence {index}: "
                f"expected {expected_text!r} but independently observed {observed_text!r}"
            )
        readback = {
            "method": method,
            "procedure": reference,
            "expected": expected_text,
            "observed": observed_text,
            "log": reference,
            "observed_utc": observed_utc,
        }
        if tolerance is not None:
            readback["tolerance"] = tolerance
        readbacks.append(readback)
    if observation["status"] in ("passed", "failed") and not readbacks:
        fail(
            f"workflow observation {observation['case_id']}: "
            "no referenced evidence contains an independent expected/observed readback"
        )
    return readbacks


def workflow_observation_to_row(
    observation: Mapping[str, Any],
    profile: Mapping[str, Any],
    expected_rows: Sequence[Mapping[str, Any]],
    bundle_root: Path,
) -> dict[str, Any] | None:
    """Translate one EVD-04/WF observation into the matching capability row.

    The workflow card carries explicit ``readbacks`` with independent expected
    and observed values plus procedure/log file references.  A pass is never
    inferred from a narrative string: mismatch, missing readback or missing
    evidence fails before the capability row can pass.
    """

    validate_planned(observation, PLANNED / "workflows" / "observation.schema.json")
    if observation["profile_id"] != profile["profile_id"]:
        fail(f"workflow observation {observation['case_id']} belongs to another profile")
    if observation.get("inventory_revision", profile["inventory_revision"]) != profile["inventory_revision"]:
        fail(f"workflow observation {observation['case_id']} belongs to another inventory revision")
    identity = ("workflow", observation["case_id"], "default")
    expected = {
        (row["kind"], row["entry_key"], row["context"]): row for row in expected_rows
    }
    expected_row = expected.get(identity)
    readbacks = (
        _workflow_evidence_readbacks(observation, bundle_root)
        if observation["status"] in ("passed", "failed")
        else []
    )
    if expected_row is None:
        return None
    if observation["status"] == "passed":
        if observation["cleanup"] != "verified" or not readbacks:
            fail(f"workflow observation {observation['case_id']} does not satisfy a pass")
        route = {
            "domain": "domain_tool", "generated": "generated_call", "standalone_script": "trusted_script",
            "managed_job": "trusted_script", "native_script": "native_script",
            "manual": "trusted_script", "native_probe": "trusted_script",
        }[observation["route"]]
        row = dict(expected_row)
        row.update(
            {
                "route": route,
                "status": "passed",
                "reason": observation.get("reason", "Workflow observation passed."),
                "prerequisites": _workflow_prerequisites(observation),
                "readbacks": readbacks,
            }
        )
        return row
    if observation["status"] == "failed":
        row = dict(expected_row)
        row.update(
            {
                "status": "failed",
                "reason": observation.get("reason", "Workflow observation failed."),
                "prerequisites": _workflow_prerequisites(observation),
                "readbacks": readbacks,
            }
        )
        return row
    if observation["status"] == "blocked":
        row = dict(expected_row)
        row.update(
            {
                "status": "blocked",
                "reason": observation.get("reason", "Workflow observation blocked."),
                "prerequisites": _workflow_prerequisites(observation),
                "readbacks": [],
            }
        )
        return row
    row = dict(expected_row)
    row["reason"] = observation.get("reason", "In scope and awaiting execution.")
    return row


def load_workflow_observations(paths: Sequence[Path | str]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for path in paths:
        value = load_json(Path(path))
        values = value
        if isinstance(value, dict):
            # A card has its own observations array of narrative strings.
            values = value.get("observations") if set(value) <= {"schema_version", "observations"} else [value]
        if not isinstance(values, list):
            fail(f"{path}: expected workflow observation, array or object with observations")
        for index, item in enumerate(values):
            if not isinstance(item, dict):
                fail(f"{path}: workflow observation {index} is not an object")
            validate_planned(item, PLANNED / "workflows" / "observation.schema.json")
            result.append(item)
    return result


def aggregate_workflow_rows(attempts):
    """Project one conservative denominator row per case, retaining raw attempts separately."""
    priority = {"passed": 0, "untested": 1, "blocked": 2, "failed": 3}
    selected = {}
    seen = set()
    for card, row in attempts:
        key = (card["case_id"], card.get("subcase", "default"), card["route"], card["run_id"],
               card.get("attempt_id", ""))
        if key in seen:
            fail(f"duplicate workflow attempt {key!r}")
        seen.add(key)
        if row is not None:
            rank = (priority[row["status"]], key)
            if card["case_id"] not in selected or rank > selected[card["case_id"]][0]:
                selected[card["case_id"]] = (rank, row)
    return [row for _, row in selected.values()]


def load_composition_run(path: Path, bundle_root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    document = load_json(path)
    if not isinstance(document, dict) or set(document) != {"record", "artifacts"}:
        fail(f"{path}: expected a composition capture with record and artifacts")
    record = document["record"]
    validate_planned(record, PLANNED / "runtime" / "composition-run.schema.json")
    if not isinstance(document["artifacts"], list) or not all(isinstance(item, dict) for item in document["artifacts"]):
        fail(f"{path}: composition artifacts must be file references")
    artifacts = [artifact_reference(bundle_root, item, "composition evidence")
                 for item in document["artifacts"]]
    available = {item["sha256"] for item in artifacts}
    required = {record["source_sha256"], record["fixture_sha256"]}
    standalone, managed = record["standalone"], record["managed"]
    for route in (standalone, managed):
        required.update(route["evidence_ids"])
        if route["result_digest"] is not None:
            required.add(route["result_digest"])
    if not required <= available:
        fail(f"{path}: composition references missing fixture, source or observation bytes")
    states = standalone["state"], managed["state"]
    states_match = states[0] == states[1] or (
        record["scenario"] == "cancel_cleanup" and managed["mode"] == "cooperative_job"
        and states == ("stopped", "cancelled")
    )
    if record["comparison"] == "equivalent" and (
        standalone["result_digest"] != managed["result_digest"]
        or not states_match
        or states[0] in ("blocked", "failed", "lost")
    ):
        fail(f"{path}: equivalent composition has different or unsettled outcomes")
    return record, artifacts


# Keep private aliases importable by the tests without exposing them in __all__.
__all__ = [
    "QualificationError",
    "SchemaValidationError",
    "ROOT",
    "PLANNED",
    "DEFAULT_CONTEXTS",
    "TARGETS",
    "TARGET_FAMILY",
    "KINDS",
    "STATUSES",
    "ROUTES",
    "PROFILE_ID_FIELDS",
    "ROW_BYTES_LIMIT",
    "SHARD_ROWS_LIMIT",
    "SHARD_COUNT_LIMIT",
    "canonical_json_bytes",
    "pretty_json_bytes",
    "sha256_bytes",
    "sha256_value",
    "loads_strict",
    "load_json",
    "parse_utc",
    "safe_resolve",
    "verify_file",
    "file_reference",
    "directory_digest",
    "artifact_reference",
    "SchemaValidator",
    "validate_planned",
    "validate_planned_pointer",
    "load_inventory",
    "inventory_target",
    "inventory_profile_kind",
    "validate_profile_inventory",
    "provider_records",
    "inventory_entries",
    "load_required_contexts",
    "resolve_contexts",
    "discover_release_entries",
    "build_denominator",
    "capability_sort_key",
    "dependency_fingerprint",
    "profile_seed",
    "compute_profile_id",
    "make_profile",
    "validate_source_identity",
    "profile_source_identity",
    "executable_build_record",
    "provider_file_fingerprint",
    "provider_capture_filename",
    "validate_profile",
    "row_identity",
    "row_digest",
    "iter_observation_rows",
    "load_observation_rows",
    "discovery_from_tool_log",
    "validate_capability_row",
    "build_capability_rows",
    "removed_entries",
    "collection_gaps",
    "profile_report",
    "load_native_runs",
    "native_run_references",
    "load_composition_run",
    "workflow_observation_to_row",
    "load_workflow_observations",
    "workflow_readback_matches",
    "aggregate_workflow_rows",
    "utc_now",
]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True,
                        help="Immutable v1 inventory artifact")
    parser.add_argument("--fixture-bundle", type=Path, required=True,
                        help="Fixture bundle file or directory")
    parser.add_argument("--target", choices=TARGETS, required=True)
    parser.add_argument("--os-version", required=True)
    parser.add_argument("--reaper-build", required=True)
    parser.add_argument("--lua-version", required=True)
    parser.add_argument("--bridge-version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--profile-kind", choices=("stock", "extensions", "custom"), required=True)
    parser.add_argument("--captured-utc", default=None)
    parser.add_argument("--contexts", type=Path, default=DEFAULT_CONTEXTS)
    parser.add_argument("--provider", action="append", default=[],
                        help="id=version or id=version@path/to/binary-or-declaration")
    parser.add_argument("--output", type=Path, help="Write profile.json and an untested denominator shard")
    args = parser.parse_args(argv)

    contexts = load_required_contexts(args.contexts)
    inventory_path = args.inventory.resolve()
    inventory = load_inventory(inventory_path)
    fixture = args.fixture_bundle.resolve()
    if fixture.is_dir():
        fixture_digest = directory_digest(fixture)
        fixture_ref = {"path": fixture.name, "bytes": 0, "sha256": fixture_digest}
    else:
        fixture_ref = file_reference(fixture.parent, fixture.name, "fixture bundle")
    inventory_ref = file_reference(inventory_path.parent, inventory_path.name, "inventory")
    providers = []
    for value in args.provider:
        identity, separator, rest = value.partition("=")
        version, at, source = rest.partition("@")
        if not separator or not identity or not version:
            parser.error("--provider expects id=version with an optional @source")
        if source:
            source_path = Path(source).resolve()
            source_ref = file_reference(source_path.parent, source_path.name, f"provider {identity}")
            fingerprint = source_ref["sha256"]
        else:
            fingerprint = sha256_value({"id": identity, "version": version or None})
        providers.append(
            {
                "id": identity,
                "version": version or None,
                "availability": "runtime_export",
                "fingerprint": fingerprint,
            }
        )
    if not providers:
        # The CLI's inventory already carries measured qualification provider
        # records.  Use their exact measured version (or null) and declaration
        # fingerprint rather than inventing an empty provider list.
        for record in inventory["qualification"].get("providers", []):
            identity = record.get("id")
            if not isinstance(identity, str) or not identity:
                continue
            version = record.get("version")
            providers.append(
                {
                    "id": identity,
                    "version": version if isinstance(version, str) and version else None,
                    "availability": record.get("availability", "runtime_export"),
                    "fingerprint": sha256_value({"id": identity, "version": version or None}),
                }
            )
    profile = make_profile(
        target=args.target,
        os_version=args.os_version,
        reaper_build=args.reaper_build,
        lua_version=args.lua_version,
        bridge_version=args.bridge_version,
        commit=args.commit,
        profile_kind=args.profile_kind,
        captured_utc=args.captured_utc or utc_now(),
        inventory_revision=inventory["inventory"]["revision"],
        inventory=inventory_ref,
        fixture_bundle=fixture_ref,
        providers=providers,
    )
    validate_profile(profile)
    release_entries = discover_release_entries(ROOT, contexts.get("release"))
    rows = build_denominator(profile, inventory, contexts, release_entries)
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "profile.json").write_bytes(pretty_json_bytes(profile))
        with (args.output / "entries-00001.jsonl").open("w", encoding="utf-8", newline="\n") as file:
            for row in rows:
                file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
    print(json.dumps(
        {
            "profile_id": profile["profile_id"],
            "inventory_revision": profile["inventory_revision"],
            "entries": len({(row["kind"], row["entry_key"]) for row in rows}),
            "contexts": len(rows),
        },
        sort_keys=True,
    ))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except QualificationError as error:
        print(f"qualification: {error}", file=sys.stderr)
        raise SystemExit(1)
