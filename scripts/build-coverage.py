#!/usr/bin/env python3
"""Assemble and verify the immutable build coverage bundle (EVD-03).

Canonical layout written by this script::

    coverage.json
    summary.json
    contexts.json
    release.json
    profiles/<profile_id>/profile.json
    profiles/<profile_id>/entries-00001.jsonl
    inventories/<sha256>.json
    fixtures/<sha256>
    logs/<sha256>
    procedures/<sha256>
    builds/<sha256>.json
    providers/<sha256>/<name>
    evidence/<document-sha256>/<original relative path>

Every path in a record is relative to the bundle root.  Rows are sorted by the
full ``(profile_id, inventory_revision, kind, entry_key, context)`` key and
streamed into UTF-8 JSONL shards of at most 4096 rows (at most 8192 shards).
All referenced bytes, counts, dates and status totals are recomputed when a
bundle is verified after an artifact download.

This module is also an importable API.  ``assemble_bundle`` accepts a source
directory; ``verify_bundle`` revalidates a published bundle and can be run with
``--check``.  The source directory format is documented in ``load_source``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import qualification as q


TARGETS = q.TARGETS
DEFAULT_MAX_SHARDS = q.SHARD_COUNT_LIMIT


class CoverageError(q.QualificationError):
    pass


def fail(message: str) -> None:
    raise CoverageError(message)


def _filesystem_path(path: Path | str) -> Path:
    """Keep long Windows paths usable throughout assembly and verification."""
    if os.name != "nt":
        return Path(path)
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _read_source(path: Path) -> dict[str, Any]:
    value = q.load_json(path)
    if not isinstance(value, dict):
        fail(f"{path}: coverage source must be an object")
    variants = value.get("variants", [])
    if not isinstance(variants, list) or not all(isinstance(item, dict) for item in variants):
        fail(f"{path}: variants must be objects")
    value["variants"] = variants
    return value


def load_source(input_dir: Path | str) -> dict[str, Any]:
    """Load a coverage source directory.

    Preferred layout::

        source.json                 # build metadata and optional overrides
        variants/<name>.json        # one variant per profile (optional)
        inventories/*.json
        fixtures/*
        observations/*.jsonl
        previous/                   # optional prior coverage bundle

    A variant names its ``inventory`` and ``fixture_bundle`` relative to this
    directory, its provider measurement files/declarations, optional
    ``observations`` (JSON/JSONL capability rows), optional
    ``workflow_observations``, ``composition_runs`` and optional ``native_runs``.
    Attempts with no inventory are listed in the top-level ``native_runs``.
    A matrix descriptor can list separate capture directories in ``sources``;
    records in each capture keep their own relative namespace.
    """

    root = _filesystem_path(input_dir)
    if not root.is_dir():
        fail(f"coverage input is not a directory: {root}")
    source_path = root / "source.json"
    if source_path.is_file():
        source = _read_source(source_path)
    else:
        source = {"schema_version": 1, "variants": []}
    variants_dir = root / "variants"
    if variants_dir.is_dir() and not source.get("capture_complete"):
        for path in sorted(variants_dir.glob("*.json")):
            source["variants"].append(_read_source(path))
    source.setdefault("schema_version", 1)
    source.setdefault("variants", [])
    source["_root"] = str(root.resolve())
    return source


def _component_sources(root: Path, source: Mapping[str, Any]):
    yield root, source
    names = source.get("sources", [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        fail("coverage sources must be relative directory paths")
    seen = {root.resolve()}
    for name in names:
        child = q.safe_resolve(root, name, "matrix coverage source")
        if child in seen or not (child / "source.json").is_file():
            fail(f"duplicate or missing matrix coverage source {name!r}")
        seen.add(child)
        document = load_source(child)
        if document.get("sources"):
            fail("nested matrix coverage sources are not supported")
        for field in ("commit", "build_version"):
            if document.get(field) != source.get(field):
                fail(f"matrix coverage source {name!r} has a different {field}")
        yield child, document


def collect_source(
    directory: Path | str, *, binary: Path | str | None = None,
    commit: str | None = None, build_version: str | None = None,
) -> Path:
    """Write the descriptor for actual writers' artifacts, including failed starts."""
    root = _filesystem_path(directory)
    root.mkdir(parents=True, exist_ok=True)
    build = q.executable_build_record(binary, version=build_version) if binary is not None else None
    commit = commit or (build["source"]["base_commit"] if build else None)
    build_version = build_version or (build["version"] if build else None)
    if not isinstance(commit, str) or not q.re.fullmatch(r"[a-f0-9]{40}", commit) or not build_version:
        fail("collecting evidence requires a full commit and build version")
    identity = q.profile_source_identity(build, target=build["target"], version=build_version, commit=commit) if build else None
    source = {
        "schema_version": 1, "build_version": build_version, "commit": commit,
        "generated_utc": q.utc_now(), "capture_complete": True, "variants": [], "native_runs": [],
    }
    by_id = {}
    for path in sorted((root / "variants").glob("*.json")):
        variant = _read_source(path)
        variant.pop("variants")
        profile, _, _ = _variant_profile(source, variant, root, commit=commit)
        if profile["bridge_version"] != build_version or ("build" not in profile):
            fail(f"{path}: profile is not bound to this release build")
        if build is not None and (profile["target"] != build["target"] or profile["source_identity"] != identity):
            fail(f"{path}: inventory capture belongs to another executable")
        if profile["profile_id"] in by_id:
            fail(f"{path}: duplicate captured profile")
        for field in ("workflow_observations", "native_runs", "composition_runs"):
            variant[field] = []
        by_id[profile["profile_id"]] = variant
        source["variants"].append(variant)

    def attach(path, field, profile_id):
        if profile_id not in by_id:
            fail(f"{path}: {field} belongs to an unknown profile {profile_id!r}")
        by_id[profile_id][field].append(q.file_reference(root, path.relative_to(root).as_posix()))

    for path in sorted((root / "workflow").glob("WF.*/*.json")):
        cards = q.load_workflow_observations([path])
        if len(cards) != 1:
            fail(f"{path}: expected one captured workflow card")
        attach(path, "workflow_observations", cards[0]["profile_id"])
    for path in sorted((root / "composition").glob("*/*.json")):
        record, _ = q.load_composition_run(path, root)
        attach(path, "composition_runs", record["profile_id"])
    for path in sorted(root.glob("*/native-run.json")):
        runs = q.load_native_runs([path], root)
        if len(runs) != 1:
            fail(f"{path}: expected one captured native attempt")
        run = runs[0]
        if build is not None and run.get("build_identity") is not None and run["build_identity"] != build:
            fail(f"{path}: native attempt belongs to another executable")
        if run["profile_id"] is None:
            source["native_runs"].append(q.file_reference(root, path.relative_to(root).as_posix()))
        else:
            attach(path, "native_runs", run["profile_id"])
    path = root / "source.json"
    _write_atomic(path, q.pretty_json_bytes(source))
    return Path(directory) / "source.json"


def _timestamp(source: Mapping[str, Any]) -> str:
    value = source.get("generated_utc")
    if value is None:
        value = q.utc_now()
    return q.parse_utc(value, "coverage generated_utc")


def _commit(source: Mapping[str, Any], variants: Sequence[Mapping[str, Any]]) -> str:
    commits = {
        variant.get("commit", source.get("commit"))
        for variant in variants
        if variant.get("commit") or source.get("commit")
    }
    if len(commits) > 1:
        fail(f"variants disagree about the build commit: {sorted(commits)!r}")
    commit = next(iter(commits), source.get("commit"))
    if not isinstance(commit, str) or not q.re.fullmatch(r"[a-f0-9]{40}", commit):
        fail("coverage source requires a full lowercase build commit")
    return commit


def _build_version(source: Mapping[str, Any]) -> str:
    value = source.get("build_version")
    if isinstance(value, str) and value:
        return value
    try:
        for line in (q.ROOT / "Cargo.toml").read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("version") and "=" in line:
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "dev"


def _provider_record(spec: Mapping[str, Any], root: Path) -> dict[str, Any]:
    provider_id = spec.get("id")
    if not isinstance(provider_id, str) or not provider_id:
        fail("provider record has no id")
    version = spec.get("version")
    if version is not None and not isinstance(version, str):
        fail(f"provider {provider_id}: version must be a string or null")
    availability = spec.get("availability", "runtime_export")
    if availability not in ("runtime_export", "installed_only", "manifest_only", "absent"):
        fail(f"provider {provider_id}: invalid availability {availability!r}")
    fingerprint = spec.get("fingerprint")
    if fingerprint is None:
        source_kind = None
        source_value = None
        for field in ("binary", "declaration"):
            if field in spec:
                source_kind, source_value = field, spec[field]
                break
        if source_kind is None:
            fail(f"provider {provider_id}: supply a binary, declaration or measured fingerprint")
        if isinstance(source_value, str):
            reference = q.file_reference(root, source_value, f"provider {provider_id} {source_kind}")
            fingerprint = reference["sha256"]
        elif isinstance(source_value, dict):
            fingerprint = q.sha256_value(source_value)
        else:
            fail(f"provider {provider_id}: {source_kind} must be a path or declaration object")
    if not isinstance(fingerprint, str) or not q.SHA256_RE.match(fingerprint):
        fail(f"provider {provider_id}: invalid fingerprint")
    result = {
        "id": provider_id,
        "version": version,
        "availability": availability,
        "fingerprint": fingerprint,
    }
    if "files" in spec:
        result["files"] = spec["files"]
    return result


def _copy_reference(
    source_root: Path,
    output_root: Path,
    reference: Mapping[str, Any],
    category: str,
    *,
    suffix: str = "",
    filename: str | None = None,
) -> dict[str, Any]:
    data = q.verify_file(source_root, reference, f"{category} reference {reference.get('path')!r}")
    digest = reference["sha256"]
    name = filename if filename is not None else digest + suffix
    relative = f"{category}/{name}"
    target = output_root / category / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if q.read_bytes(target) != data:
            fail(f"content-addressed collision in {relative}")
    else:
        target.write_bytes(data)
    return {"path": relative, "bytes": len(data), "sha256": digest}


def _reference_root(source_root: Path, previous_root: Path | None, reference: Mapping[str, Any]) -> Path:
    relative = reference.get("path")
    if isinstance(relative, str) and (source_root / relative).exists():
        return source_root
    if previous_root is not None and isinstance(relative, str) and (previous_root / relative).exists():
        return previous_root
    return source_root


def _rewrite_row_refs(
    row: dict[str, Any],
    source_root: Path,
    output_root: Path,
    previous_root: Path | None = None,
) -> dict[str, Any]:
    row = json.loads(q.canonical_json_bytes(row))
    for index, readback in enumerate(row["readbacks"]):
        procedure_root = _reference_root(source_root, previous_root, readback["procedure"])
        log_root = _reference_root(source_root, previous_root, readback["log"])
        readback["procedure"] = _copy_reference(
            procedure_root, output_root, readback["procedure"], "procedures"
        )
        readback["log"] = _copy_reference(log_root, output_root, readback["log"], "logs")
    return row


def _write_atomic(path: Path, data: bytes) -> None:
    path = _filesystem_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def shard_rows(
    rows: Sequence[Mapping[str, Any]],
    directory: Path | str,
    *,
    max_records: int = q.SHARD_ROWS_LIMIT,
    max_shards: int = q.SHARD_COUNT_LIMIT,
    prefix: str = "entries",
) -> list[dict[str, Any]]:
    """Stream sorted rows into JSONL shards and return manifest references."""

    if not 1 <= max_records <= q.SHARD_ROWS_LIMIT:
        fail(f"shard size must be between 1 and {q.SHARD_ROWS_LIMIT}")
    if not 1 <= max_shards <= q.SHARD_COUNT_LIMIT:
        fail(f"shard count must be between 1 and {q.SHARD_COUNT_LIMIT}")
    ordered = sorted(rows, key=q.capability_sort_key)
    if not ordered:
        fail("cannot write an empty capability denominator")
    directory = _filesystem_path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    count = (len(ordered) + max_records - 1) // max_records
    if count > max_shards:
        fail(f"profile needs {count} shards, above the {max_shards} shard limit")
    references: list[dict[str, Any]] = []
    for shard_index in range(count):
        chunk = ordered[shard_index * max_records : (shard_index + 1) * max_records]
        lines: list[bytes] = []
        for row in chunk:
            line = json.dumps(
                row,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            if len(line) + 1 > q.ROW_BYTES_LIMIT:
                fail(
                    f"serialized row for {row.get('kind')} {row.get('entry_key')} "
                    f"exceeds the 1 MiB limit"
                )
            lines.append(line + b"\n")
        relative = f"{prefix}-{shard_index + 1:05d}.jsonl"
        data = b"".join(lines)
        _write_atomic(directory / relative, data)
        references.append(
            {
                "file": {
                    "path": (directory / relative).relative_to(directory.parent).as_posix()
                    if directory.name == directory.parent.name
                    else relative,
                    "bytes": len(data),
                    "sha256": q.sha256_bytes(data),
                },
                "records": len(chunk),
            }
        )
    return references


def release_entries_for_profile(
    inventory: Mapping[str, Any],
    profile: Mapping[str, Any],
    release_entries: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Return the release surface relevant to one profile.

    A completely empty installation/profile has no provider or release surface
    to join with.  This keeps the explicit empty-denominator state free of
    invented tool/workflow rows while every non-empty 125k-action profile still
    receives the finite release inventory.
    """

    catalogs = inventory.get("catalogs", {})
    empty = not any(catalogs.get(name) for name in ("apis", "actions", "extensions"))
    if empty and not profile.get("providers"):
        return []
    return list(release_entries)


def _copy_inventory(source_root: Path, output_root: Path, reference: Mapping[str, Any]) -> dict[str, Any]:
    return _copy_reference(source_root, output_root, reference, "inventories", suffix=".json")


def _copy_fixture(source_root: Path, output_root: Path, reference: Mapping[str, Any]) -> dict[str, Any]:
    return _copy_reference(source_root, output_root, reference, "fixtures")


def _previous_bundle(source_root: Path, source: Mapping[str, Any]) -> Path | None:
    previous = source.get("previous") or source.get("previous_bundle")
    if previous is None:
        candidate = source_root / "previous"
        return candidate if candidate.is_dir() else None
    path = _filesystem_path(source_root / previous).resolve(strict=True)
    if not path.is_dir():
        fail(f"previous bundle is not a directory: {path}")
    return path


def load_bundle_rows(
    bundle: Path | str,
    profile_id: str | None = None,
    *,
    verify: bool = True,
    target: str | None = None,
    profile_sha256: str | None = None,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], list[dict[str, Any]]]]]:
    """Load ``(manifest, [(profile_summary, rows)])`` from a published bundle."""

    root = _filesystem_path(bundle)
    manifest = q.load_json(root / "coverage.json")
    result: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for target_name, target_summary in manifest["targets"].items():
        if target is not None and target_name != target:
            continue
        if target_summary["native_status"] != "measured":
            continue
        for summary in target_summary["profiles"]:
            if profile_sha256 is not None and summary["profile"]["sha256"] != profile_sha256:
                continue
            profile = None
            reference = summary["profile"]
            if verify or (profile_id is not None and reference["sha256"] != profile_id):
                profile_bytes = q.verify_file(root, reference, "profile")
                profile = q.loads_strict(profile_bytes.decode("utf-8"), reference["path"])
                if profile_id is not None and profile_id not in (reference["sha256"], profile["profile_id"]):
                    continue
                q.validate_profile(profile)
                if profile["target"] != target_name or profile["commit"] != manifest["commit"]:
                    fail(f"profile {profile['profile_id']}: target or commit does not match the manifest")
            rows: list[dict[str, Any]] = []
            for shard in summary["shards"]:
                data = q.verify_file(root, shard["file"], "shard")
                lines = data.decode("utf-8").splitlines()
                if len(lines) != shard["records"]:
                    fail(f"shard {shard['file']['path']}: record count mismatch")
                for line in lines:
                    if not line:
                        continue
                    row = q.loads_strict(line, shard["file"]["path"])
                    if profile is not None and (
                        row.get("profile_id") != profile["profile_id"]
                        or row.get("inventory_revision") != profile["inventory_revision"]
                    ):
                        fail(f"{shard['file']['path']}: row belongs to another profile or inventory")
                    rows.append(row)
            result.append((summary, rows))
    return manifest, result


def _previous_rows(
    previous: Path | None,
    profile_kind: str,
    target: str,
    previous_profile_id: str | None,
) -> list[dict[str, Any]]:
    if previous is None:
        return []
    manifest = q.load_json(previous / "coverage.json")
    candidates: list[tuple[str, str, str, list[dict[str, Any]]]] = []
    for target_name, target_summary in manifest["targets"].items():
        for summary in target_summary["profiles"]:
            profile_bytes = q.verify_file(previous, summary["profile"], "previous profile")
            profile = q.loads_strict(profile_bytes.decode("utf-8"), summary["profile"]["path"])
            rows: list[dict[str, Any]] = []
            for shard in summary["shards"]:
                data = q.verify_file(previous, shard["file"], "previous shard")
                for line in data.decode("utf-8").splitlines():
                    if line:
                        rows.append(q.loads_strict(line, shard["file"]["path"]))
            candidates.append((profile["profile_id"], profile["profile_kind"], target_name, rows))
    if previous_profile_id is not None:
        matches = [row for row in candidates if row[0] == previous_profile_id]
    else:
        matches = [row for row in candidates if row[1] == profile_kind and row[2] == target]
        if not matches:
            matches = [row for row in candidates if row[1] == profile_kind]
    if len(matches) > 1:
        fail(
            f"multiple previous profiles match kind={profile_kind!r} target={target!r}; "
            "name previous_profile_id"
        )
    return [] if not matches else matches[0][3]


def _variant_profile(
    source: Mapping[str, Any],
    variant: Mapping[str, Any],
    source_root: Path,
    *,
    commit: str,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(variant, dict):
        fail("variant is not an object")
    target = variant.get("target", source.get("target"))
    if target not in TARGETS:
        fail(f"variant target is missing or unknown: {target!r}")
    profile_kind = variant.get("profile_kind")
    if profile_kind not in ("stock", "extensions", "custom"):
        fail(f"variant profile_kind is invalid: {profile_kind!r}")
    inventory_path = variant.get("inventory")
    fixture_path = variant.get("fixture_bundle")
    if not isinstance(inventory_path, str) or not inventory_path:
        fail("variant has no inventory path")
    if not isinstance(fixture_path, str) or not fixture_path:
        fail("variant has no fixture_bundle path")
    inventory_source = q.safe_resolve(source_root, inventory_path, "variant inventory")
    inventory = q.load_inventory(inventory_source)
    inventory_ref = q.file_reference(source_root, inventory_path, "variant inventory")
    fixture_source = q.safe_resolve(source_root, fixture_path, "variant fixture bundle")
    if fixture_source.is_dir():
        fail(
            "fixture_bundle must be a regular file (for example a JSON or tar "
            "manifest) so the profile file reference has verifiable bytes"
        )
    fixture_ref = q.file_reference(source_root, fixture_path, "variant fixture bundle")
    providers = [
        _provider_record(item, source_root)
        for item in variant.get("providers", [])
    ]
    revision = variant.get("inventory_revision", inventory["inventory"]["revision"])
    if revision != inventory["inventory"]["revision"]:
        fail(
            f"variant inventory_revision {revision!r} does not match "
            f"{inventory['inventory']['revision']!r}"
        )
    source_identity = variant.get("source_identity", source.get("source_identity"))
    profile = q.make_profile(
        target=target,
        os_version=variant.get("os_version", source.get("os_version")),
        reaper_build=variant.get("reaper_build", inventory["inventory"]["reaper_build"]),
        lua_version=variant.get("lua_version", inventory["inventory"]["lua_version"]),
        bridge_version=variant.get("bridge_version", inventory["inventory"]["bridge_version"]),
        commit=variant.get("commit", commit),
        profile_kind=profile_kind,
        captured_utc=variant.get("captured_utc", source.get("generated_utc") or q.utc_now()),
        inventory_revision=revision,
        inventory=inventory_ref,
        fixture_bundle=fixture_ref,
        providers=providers,
        source_identity=source_identity,
        build=variant.get("build"),
    )
    if "profile_id" in variant and profile["profile_id"] != variant["profile_id"]:
        fail("capture profile_id differs from its verified inventory, provider or build inputs")
    q.validate_profile(profile, source_root)
    q.validate_profile_inventory(profile, inventory)
    if profile["commit"] != commit:
        fail("profile commit does not match the coverage build")
    return profile, inventory, []


def _evidence_documents(descriptor: Mapping[str, Any], field: str, root: Path):
    values = descriptor.get(field, [])
    if not isinstance(values, list):
        fail(f"{field} must be a list of relative paths or file references")
    for value in values:
        reference = q.file_reference(root, value, field) if isinstance(value, str) else value
        q.verify_file(root, reference, field)
        yield q.safe_resolve(root, reference["path"], field), reference


def _evidence_index(references):
    result = {}
    for reference in references:
        path = reference["path"]
        if path in result and result[path] != reference:
            fail(f"conflicting references to captured evidence {path}")
        result[path] = reference
    return result


def _publish_evidence_group(source_root, output, reference, artifacts):
    """Preserve the writer's exact bytes and relative paths in a digest namespace."""
    prefix = f"evidence/{reference['sha256']}"

    def publish(item):
        data = q.verify_file(source_root, item, "captured evidence")
        relative = f"{prefix}/{item['path']}"
        path = output / relative
        if not path.exists():
            _write_atomic(path, data)
        result = {**item, "path": relative}
        q.verify_file(output, result, "published evidence")
        return result

    index = _evidence_index(artifacts)
    return {"file": publish(reference), "artifacts": [publish(index[key]) for key in sorted(index)]}


def _open_evidence_group(root, group):
    reference = group["file"]
    prefix = f"evidence/{reference['sha256']}/"
    for item in (reference, *group["artifacts"]):
        if not item["path"].startswith(prefix):
            fail("published evidence reference lies outside its capture namespace")
        q.verify_file(root, item, "published evidence")
    evidence_root = q.safe_resolve(root, prefix.rstrip("/"), "evidence namespace")
    path = q.safe_resolve(evidence_root, reference["path"][len(prefix):], "evidence document")
    index = _evidence_index({**item, "path": item["path"][len(prefix):]} for item in group["artifacts"])
    return evidence_root, path, index


def _workflow_document(path, root, profile, expected_rows):
    cards = q.load_workflow_observations([path])
    attempts = [(card, q.workflow_observation_to_row(card, profile, expected_rows, root)) for card in cards]
    artifacts = [q.artifact_reference(root, item, "workflow evidence")
                 for card in cards for item in card["evidence"]]
    return attempts, artifacts


def _composition_document(path, root, profile):
    record, artifacts = q.load_composition_run(path, root)
    if (record["profile_id"] != profile["profile_id"]
            or record["inventory_revision"] != profile["inventory_revision"]):
        fail("composition run belongs to another profile or inventory revision")
    return record, artifacts


def _native_document(path, root):
    runs = q.load_native_runs([path], root)
    targets = {run["target"] for run in runs}
    if len(targets) != 1:
        fail(f"{path}: native run document must belong to exactly one target")
    return runs, [reference for run in runs for reference in _native_artifacts(run, root)]


def _json_objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _json_objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_objects(item)


def _native_artifacts(run, root):
    """Verify nested load/startup references without rewriting the captured report."""
    references = _evidence_index(q.native_run_references(run))
    if "load_report" not in run:
        return list(references.values())
    report_path = run["load_report"]["path"]
    if not report_path.endswith(".json") and "build_identity" not in run:
        return list(references.values())
    report = q.load_json(q.safe_resolve(root, report_path, "native load report"))
    if not isinstance(report, dict):
        fail(f"{report_path}: native load report is not an object")
    for field in ("run_id", "target", "profile_id"):
        if field in report and report[field] != run[field]:
            fail(f"{report_path}: native load report {field} does not match its attempt")
    if "events" in report and report["events"] != run["events"]:
        fail(f"{report_path}: native load phase events do not match its attempt")
    if "final_phase_events" in report and report["final_phase_events"] != run["events"]:
        fail(f"{report_path}: native load final phases do not match its attempt")
    if report.get("process_disposition") and report["process_disposition"].get("cleanup") != run["cleanup"]:
        fail(f"{report_path}: native load report cleanup does not match its attempt")
    provisioned = report.get("source_identity")
    if run["state"] == "passed" and "build_identity" in run and isinstance(provisioned, dict):
        embedded = {key: value for key, value in run["build_identity"].items() if key != "binary_sha256"}
        if (provisioned.get("embedded_build_identity") != embedded
                or provisioned.get("binary_sha256") != run["build_identity"]["binary_sha256"]):
            fail(f"{report_path}: provisioned executable is different from the one named by the native attempt")

    documents = [report]
    visited = {report_path}
    required_digests = set()
    while documents:
        document = documents.pop()
        for item in _json_objects(document):
            if "path" in item and "sha256" in item and (
                "description" in item or set(item) == {"path", "bytes", "sha256"}
            ):
                reference = q.artifact_reference(root, item, "native report evidence")
            elif "evidence_path" in item and "evidence_id" in item:
                reference = q.artifact_reference(
                    root, {"path": item["evidence_path"], "sha256": item["evidence_id"]}, "native raw evidence"
                )
            else:
                reference = None
            if reference is not None:
                if references.setdefault(reference["path"], reference) != reference:
                    fail(f"conflicting native report reference {reference['path']!r}")
                child = reference["path"]
                if child.endswith(".json") and child not in visited:
                    visited.add(child)
                    documents.append(q.load_json(q.safe_resolve(root, child, "native report evidence")))
            if isinstance(item.get("evidence_id"), str):
                required_digests.add(item["evidence_id"])
            if isinstance(item.get("raw_samples"), list):
                required_digests.update(item["raw_samples"])
    if run["state"] == "passed" and required_digests - {item["sha256"] for item in references.values()}:
        fail(f"{report_path}: native pass has missing original measurement or interruption evidence")
    return list(references.values())


def _check_native_attempt(run, profiles, *, target, build_version, commit, claimed_profile=None):
    if run["target"] != target:
        fail(f"native run {run['run_id']} is filed under the wrong target")
    profile_id = run["profile_id"]
    if claimed_profile is not None and profile_id != claimed_profile:
        fail(f"native run {run['run_id']} does not belong to the claimed profile")
    if (profile_id is not None and profile_id not in profiles) or (run["state"] == "passed" and profile_id is None):
        fail(f"native run {run['run_id']} belongs to an unknown profile")
    identity = None
    if "build_identity" in run:
        identity = q.profile_source_identity(run["build_identity"], target=target, version=build_version, commit=commit)
    if profile_id is not None:
        profile = profiles[profile_id]
        if profile["target"] != target or profile["reaper_build"] != run["host_build"]:
            fail(f"native run {run['run_id']} does not match its profile target/host build")
        if "build" in profile and identity != profile["source_identity"]:
            fail(f"native run {run['run_id']} belongs to another executable build")


def _check_restart_links(runs):
    by_id = {}
    for run in runs:
        if run["run_id"] in by_id:
            fail(f"duplicate native run ID {run['run_id']!r} for {run['target']}")
        by_id[run["run_id"]] = run
    for run in runs:
        if run.get("attempt") == "restart":
            first = by_id.get(run["previous_run_id"])
            if (not first or first.get("attempt") != "main"
                    or run.get("build_identity") != first.get("build_identity")
                    or run["started_utc"] < first["started_utc"]):
                fail(f"native restart {run['run_id']} has no matching first attempt")
            if first["state"] == run["state"] == "passed" and first["host_build"] != run["host_build"]:
                fail(f"native restart {run['run_id']} observed a different REAPER build")


def assemble_bundle(
    input_dir: Path | str,
    output_dir: Path | str,
    *,
    contexts_path: Path | str | None = None,
    release_root: Path | str | None = None,
    source: Mapping[str, Any] | None = None,
    max_records: int = q.SHARD_ROWS_LIMIT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generate and verify one coverage bundle.  Returns ``(manifest, summary)``."""

    source_root = _filesystem_path(input_dir)
    if source is None:
        source = load_source(source_root)
    output = _filesystem_path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    contexts = q.load_required_contexts(contexts_path)
    release = dict(contexts.get("release") or {})
    release.update(source.get("release") or {})
    release_entries = q.discover_release_entries(release_root or q.ROOT, release)
    commit = _commit(source, source.get("variants", []))
    generated_utc = _timestamp(source)
    build_version = _build_version(source)
    components = list(_component_sources(source_root, source))

    # Persist the exact context and release inventory used by this bundle so
    # artifact verification does not depend on a later checkout.
    _write_atomic(output / "contexts.json", q.pretty_json_bytes({k: v for k, v in contexts.items() if k != "_path"}))
    _write_atomic(output / "release.json", q.pretty_json_bytes({"entries": release_entries}))

    target_overrides = {}
    for _, component in components:
        overrides = component.get("targets", {})
        if not isinstance(overrides, dict) or set(overrides) - set(TARGETS):
            fail("coverage source targets must be an object with named targets")
        for target, override in overrides.items():
            if target in target_overrides and target_overrides[target] != override:
                fail(f"conflicting coverage source overrides for {target}")
            target_overrides[target] = override
    target_summaries: dict[str, dict[str, Any]] = {}
    profile_summaries: dict[str, list[dict[str, Any]]] = {target: [] for target in TARGETS}
    summary_profiles: list[dict[str, Any]] = []

    seen_profiles: dict[str, dict[str, Any]] = {}
    capability_validator = q.SchemaValidator(q.PLANNED / "evidence" / "capability.schema.json")
    captured_profiles = {root: {} for root, _ in components}
    native_descriptors = [(root, component, None) for root, component in components]
    for source_root, component, variant in (
        (root, component, variant)
        for root, component in components for variant in component.get("variants", [])
    ):
        profile, inventory, _ = _variant_profile(
            component, variant, source_root, commit=commit
        )
        if "build" in profile and profile["bridge_version"] != build_version:
            fail("profile executable version does not match the coverage build")
        previous = _previous_bundle(source_root, component)
        previous_rows = _previous_rows(
            previous,
            profile["profile_kind"],
            profile["target"],
            variant.get("previous_profile_id"),
        )
        expected_rows = q.build_denominator(
            profile,
            inventory,
            contexts,
            release_entries_for_profile(inventory, profile, release_entries),
        )
        observed_rows: list[dict[str, Any]] = []
        for path, _ in _evidence_documents(variant, "observations", source_root):
            observed_rows.extend(q.iter_observation_rows(path))
        workflow_attempts = []
        workflow_refs = []
        for path, reference in _evidence_documents(variant, "workflow_observations", source_root):
            attempts, artifacts = _workflow_document(path, source_root, profile, expected_rows)
            workflow_attempts.extend(attempts)
            workflow_refs.append(_publish_evidence_group(source_root, output, reference, artifacts))
        observed_rows.extend(q.aggregate_workflow_rows(workflow_attempts))
        composition_refs = []
        for path, reference in _evidence_documents(variant, "composition_runs", source_root):
            _, artifacts = _composition_document(path, source_root, profile)
            composition_refs.append(_publish_evidence_group(source_root, output, reference, artifacts))
        native_descriptors.append((source_root, variant, profile["profile_id"]))

        rows = q.build_capability_rows(
            profile,
            expected_rows,
            observed_rows,
            previous_rows,
            bundle_root=source_root,
        )
        # Reverify every row against the exact denominator and profile before
        # any bytes are copied into the published bundle.
        expected_map = {
            (row["kind"], row["entry_key"], row["context"]): row for row in expected_rows
        }
        seen_rows: set[tuple[str, str, str]] = set()
        for row in rows:
            identity = (row["kind"], row["entry_key"], row["context"])
            if identity in seen_rows:
                fail(f"duplicate capability row {identity!r}")
            seen_rows.add(identity)
            # Fresh rows were verified against the source root while merging;
            # carried rows reference the previous immutable bundle.  The copy
            # below resolves each reference from its owning root and the final
            # output validation rechecks every published byte/digest.
            q.validate_capability_row(row, profile, expected_map, None,
                                      schema_validator=capability_validator)
        if seen_rows != set(expected_map):
            fail("capability rows do not exactly match the expected denominator")

        gaps = q.collection_gaps(inventory)
        report = q.profile_report(
            profile,
            expected_rows,
            rows,
            inventory_checked=True,
            opaque_gaps=gaps,
        )
        removed = q.removed_entries(expected_rows, previous_rows)

        # Copy immutable source bytes and rewrite only bundle-relative paths.
        profile_copy = json.loads(q.canonical_json_bytes(profile))
        profile_copy["inventory"] = _copy_inventory(source_root, output, profile["inventory"])
        profile_copy["fixture_bundle"] = _copy_fixture(source_root, output, profile["fixture_bundle"])
        if "build" in profile:
            profile_copy["build"] = _copy_reference(source_root, output, profile["build"], "builds", suffix=".json")
        for provider in profile_copy["providers"]:
            if "files" in provider:
                provider["files"] = [
                    _copy_reference(source_root, output, reference, f"providers/{reference['sha256']}",
                                    filename=Path(reference["path"]).name)
                    for reference in provider["files"]
                ]
        rows = [
            _rewrite_row_refs(dict(row), source_root, output, previous)
            for row in rows
        ]
        q.validate_profile(profile_copy, output)
        for row in rows:
            q.validate_capability_row(row, profile_copy, expected_map, output,
                                      schema_validator=capability_validator)

        profile_dir = output / "profiles" / profile_copy["profile_id"]
        _write_atomic(profile_dir / "profile.json", q.pretty_json_bytes(profile_copy))
        profile_ref = q.file_reference(output, profile_dir.relative_to(output).as_posix() + "/profile.json", "profile")
        if rows:
            shards = shard_rows(rows, profile_dir, max_records=max_records)
            # shard_rows otherwise assumes the directory parent is the bundle root.
            for shard in shards:
                shard["file"]["path"] = f"profiles/{profile_copy['profile_id']}/{shard['file']['path']}"
                shard["file"] = q.file_reference(output, shard["file"]["path"], "shard")
        else:
            # An empty denominator has no rows to shard.  ``shards: []`` is the
            # only non-fabricated representation; the manifest still carries a
            # profile log and explicit zero totals.
            shards = []

        diff_name = q.sha256_value(
            {"kind": "diff", "profile_id": profile_copy["profile_id"], "removed": removed}
        )
        diff_path = output / "logs" / diff_name
        _write_atomic(
            diff_path,
            q.pretty_json_bytes(
                {
                    "profile_id": profile_copy["profile_id"],
                    "removed": removed,
                    "added": sorted(
                        {
                            (row["kind"], row["entry_key"], row["context"])
                            for row in expected_rows
                        }
                        - {
                            (row["kind"], row["entry_key"], row["context"])
                            for row in previous_rows
                        }
                    ),
                }
            ),
        )
        log_refs: dict[str, dict[str, Any]] = {}
        for row in rows:
            for readback in row["readbacks"]:
                log_refs[readback["log"]["path"]] = readback["log"]
        log_refs[diff_path.relative_to(output).as_posix()] = q.file_reference(
            output, diff_path.relative_to(output).as_posix(), "diff log"
        )
        profile_log = {
            "profile_id": profile_copy["profile_id"],
            "inventory_revision": profile_copy["inventory_revision"],
            "counts": report["counts"],
            "coverage": report["coverage"],
            "removed": removed,
        }
        log_data = q.pretty_json_bytes(profile_log)
        log_name = q.sha256_bytes(log_data)
        _write_atomic(output / "logs" / log_name, log_data)
        log_refs[f"logs/{log_name}"] = q.file_reference(output, f"logs/{log_name}", "profile log")
        logs = [log_refs[key] for key in sorted(log_refs)]

        summary = {
            "profile": profile_ref,
            "shards": shards,
            "counts": report["counts"],
            "inventory_checked": report["inventory_checked"],
            "complete_reachability": report["complete_reachability"],
            "coverage": report["coverage"],
            "manual_dates_utc": report["manual_dates_utc"],
            "logs": logs,
            "workflow_observations": workflow_refs,
            "composition_runs": composition_refs,
            "discovery": {
                "expected_entries": report["expected_entries"],
                "discovered_entries": report["discovered_entries"],
                "opaque_gaps": report["opaque_gaps"],
            },
            "reachability": {
                "required_contexts": report["required_contexts"],
                "reachable_contexts": report["route_reachable"],
            },
            "composition": report["composition"],
            "removed": removed,
        }
        q.validate_planned_pointer(
            summary,
            q.PLANNED / "evidence" / "coverage-manifest.schema.json",
            "#/$defs/profile_summary",
        )
        if profile_copy["profile_id"] in seen_profiles:
            fail(f"duplicate profile id {profile_copy['profile_id']!r}")
        seen_profiles[profile_copy["profile_id"]] = profile_copy
        captured_profiles[source_root][profile_copy["profile_id"]] = profile_copy
        profile_summaries[profile_copy["target"]].append(summary)
        summary_profiles.append(
            {
                **report,
                "target": profile_copy["target"],
                "profile_kind": profile_copy["profile_kind"],
                "opaque_surfaces": gaps,
                "removed": removed,
            }
        )

    native_runs = {target: [] for target in TARGETS}
    native_refs = {target: [] for target in TARGETS}
    for source_root, descriptor, profile_id in native_descriptors:
        for path, reference in _evidence_documents(descriptor, "native_runs", source_root):
            runs, artifacts = _native_document(path, source_root)
            target = runs[0]["target"]
            for run in runs:
                _check_native_attempt(run, captured_profiles[source_root], target=target,
                                      build_version=build_version, commit=commit, claimed_profile=profile_id)
            native_runs[target].extend(runs)
            native_refs[target].append(_publish_evidence_group(source_root, output, reference, artifacts))

    for target in TARGETS:
        override = target_overrides.get(target)
        profiles = sorted(profile_summaries[target], key=lambda item: item["profile"]["sha256"])
        attempts = native_runs[target]
        _check_restart_links(attempts)
        if override is not None:
            if not isinstance(override, dict):
                fail(f"target override {target} must be an object")
            status = override.get("native_status")
            reason = override.get("reason")
            if status not in ("measured", "blocked", "untested"):
                fail(f"target override {target} has invalid native_status")
            if not isinstance(reason, str) or not reason:
                fail(f"target override {target} has no reason")
            if status == "measured" and not profiles:
                fail(f"target override {target} claims measured without a profile")
            if status != "measured" and profiles:
                fail(f"target override {target} hides {len(profiles)} named profiles")
            target_summaries[target] = {
                "native_status": status,
                "reason": reason,
                "profiles": profiles if status == "measured" else [],
            }
        elif profiles:
            target_summaries[target] = {
                "native_status": "measured",
                "reason": f"{len(profiles)} named qualification profile(s) in this build.",
                "profiles": profiles,
            }
        elif attempts:
            target_summaries[target] = {
                "native_status": "blocked",
                "reason": "Native attempts were retained, but none produced a named qualification profile.",
                "profiles": [],
            }
        else:
            target_summaries[target] = {
                "native_status": "untested",
                "reason": "No native qualification profile was supplied for this build.",
                "profiles": [],
            }
        if attempts:
            if target_summaries[target]["native_status"] == "untested":
                fail(f"target override {target} labels retained native attempts as untested")
            target_summaries[target]["native_runs"] = sorted(native_refs[target], key=lambda item: item["file"]["path"])

    manifest = {
        "schema_version": 1,
        "build_version": build_version,
        "commit": commit,
        "generated_utc": generated_utc,
        "targets": target_summaries,
    }
    q.validate_planned(manifest, q.PLANNED / "evidence" / "coverage-manifest.schema.json")
    _write_atomic(output / "coverage.json", q.pretty_json_bytes(manifest))
    summary_document = {
        "schema_version": 1,
        "build_version": build_version,
        "commit": commit,
        "generated_utc": generated_utc,
        "profiles": sorted(summary_profiles, key=lambda item: item["profile_id"]),
        "targets": {
            target: {
                "native_status": value["native_status"],
                "reason": value["reason"],
                "profiles": len(value["profiles"]),
                "native_attempts": len(native_runs[target]),
            }
            for target, value in target_summaries.items()
        },
        "total_expected_contexts": sum(item["expected_contexts"] for item in summary_profiles),
        "total_passed_contexts": sum(item["counts"]["passed"] for item in summary_profiles),
    }
    _write_atomic(output / "summary.json", q.pretty_json_bytes(summary_document))
    verify_bundle(output)
    return manifest, summary_document


def _load_jsonl_reference(root: Path, reference: Mapping[str, Any], label: str) -> list[dict[str, Any]]:
    data = q.verify_file(root, reference, label)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        fail(f"{label}: not UTF-8: {error}")
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line:
            continue
        row = q.loads_strict(line, f"{label}:{number}")
        if not isinstance(row, dict):
            fail(f"{label}:{number}: row is not an object")
        if len(line.encode("utf-8")) + 1 > q.ROW_BYTES_LIMIT:
            fail(f"{label}:{number}: row exceeds the 1 MiB limit")
        rows.append(row)
    return rows


def _trusted_release_entries(path: Path | str) -> list[Mapping[str, Any]]:
    document = q.load_json(Path(path))
    if isinstance(document, dict) and isinstance(document.get("entries"), list):
        entries = document["entries"]
    elif isinstance(document, dict) and isinstance(document.get("release"), dict):
        entries = q.discover_release_entries(q.ROOT, document["release"])
    else:
        fail(f"{path}: trusted release inventory has neither entries nor release")
    if not all(isinstance(item, dict) for item in entries):
        fail(f"{path}: trusted release entries must be objects")
    return entries


def _row_evidence_content(row):
    """Compare readbacks across source/output paths without ignoring their digests."""
    row = json.loads(q.canonical_json_bytes(row))
    for readback in row["readbacks"]:
        for key in ("procedure", "log"):
            del readback[key]["path"]
    return row


def verify_bundle(
    bundle_dir: Path | str,
    *,
    contexts_path: Path | str | None = None,
    release_root: Path | str | None = None,
    trusted_release: Path | str | None = None,
) -> dict[str, Any]:
    """Recompute and verify a published bundle.

    ``contexts_path`` and ``trusted_release`` are explicit trusted inputs.  When
    supplied (release CI always supplies both), the bundle's own
    ``contexts.json``/``release.json`` must match them byte-semantically before
    they are used.  Without them the check is a bundle-local structural check,
    never a claim that the bundle is its own trust root.
    """

    root = _filesystem_path(bundle_dir)
    trusted = contexts_path is not None or trusted_release is not None
    bundle_contexts = q.load_json(root / "contexts.json")
    if contexts_path is not None:
        contexts = q.load_required_contexts(contexts_path)
        trusted_contexts = {key: value for key, value in contexts.items() if key != "_path"}
        if q.canonical_json_bytes(bundle_contexts) != q.canonical_json_bytes(trusted_contexts):
            fail("bundle contexts.json does not match the pinned trusted contexts")
    else:
        contexts = q.load_required_contexts(root / "contexts.json")
    release_document = q.load_json(root / "release.json")
    release_entries = release_document.get("entries")
    if not isinstance(release_entries, list):
        fail("release.json has no entry list")
    if trusted_release is not None:
        pinned_entries = _trusted_release_entries(trusted_release)
        if q.canonical_json_bytes(release_entries) != q.canonical_json_bytes(pinned_entries):
            fail("bundle release.json does not match the pinned trusted release inventory")
        release_entries = pinned_entries
    manifest = q.load_json(root / "coverage.json")
    q.validate_planned(manifest, q.PLANNED / "evidence" / "coverage-manifest.schema.json")
    if set(manifest["targets"]) != set(TARGETS):
        fail("coverage manifest does not contain exactly the five target slots")
    if not q.re.fullmatch(r"[a-f0-9]{40}", manifest["commit"]):
        fail("coverage manifest commit is not a full lowercase Git commit")
    q.parse_utc(manifest["generated_utc"], "coverage generated_utc")

    total_profiles = 0
    total_rows = 0
    capability_validator = q.SchemaValidator(q.PLANNED / "evidence" / "capability.schema.json")
    seen_profiles = set()
    native_runs = {target: [] for target in TARGETS}
    workflow_observations = {}
    composition_runs = {}
    for target in TARGETS:
        target_summary = manifest["targets"][target]
        status = target_summary["native_status"]
        profiles = target_summary["profiles"]
        if status == "measured":
            if not profiles:
                fail(f"target {target}: measured without a named profile")
        elif profiles:
            fail(f"target {target}: {status} target carries profiles")

        target_profiles = {}
        for summary in profiles:
            total_profiles += 1
            profile_bytes = q.verify_file(root, summary["profile"], "profile")
            profile = q.loads_strict(profile_bytes.decode("utf-8"), summary["profile"]["path"])
            q.validate_profile(profile, root)
            if profile["target"] != target:
                fail(f"profile {profile['profile_id']} is filed under the wrong target")
            profile_id = profile["profile_id"]
            if profile_id in seen_profiles:
                fail(f"duplicate published profile {profile_id!r}")
            seen_profiles.add(profile_id)
            target_profiles[profile_id] = profile
            if profile["commit"] != manifest["commit"] or (
                "build" in profile and profile["bridge_version"] != manifest["build_version"]
            ):
                fail(f"profile {profile_id}: coverage build identity mismatch")
            inventory_bytes = q.verify_file(root, profile["inventory"], "inventory")
            inventory = q.loads_strict(inventory_bytes.decode("utf-8"), profile["inventory"]["path"])
            # The inventory was already schema-validated at build time; load it
            # through the same semantic checks without rewriting the file ref.
            q.load_inventory(root / profile["inventory"]["path"])
            q.validate_profile_inventory(profile, inventory)
            q.verify_file(root, profile["fixture_bundle"], "fixture bundle")
            expected_rows = q.build_denominator(
                profile,
                inventory,
                contexts,
                release_entries_for_profile(inventory, profile, release_entries),
            )
            expected_map = {
                (row["kind"], row["entry_key"], row["context"]): row for row in expected_rows
            }
            rows: list[dict[str, Any]] = []
            seen: set[tuple[str, str, str]] = set()
            shard_total = 0
            if expected_map:
                if not 1 <= len(summary["shards"]) <= q.SHARD_COUNT_LIMIT:
                    fail(f"profile {profile['profile_id']}: shard count outside 1..8192")
            elif summary["shards"]:
                fail(f"profile {profile['profile_id']}: empty denominator must not carry shards")
            for shard in summary["shards"]:
                shard_rows = _load_jsonl_reference(root, shard["file"], "shard")
                if not 1 <= len(shard_rows) <= q.SHARD_ROWS_LIMIT:
                    fail(f"profile {profile['profile_id']}: shard has invalid row count")
                if len(shard_rows) != shard["records"]:
                    fail(f"profile {profile['profile_id']}: shard record count mismatch")
                shard_total += len(shard_rows)
                for row in shard_rows:
                    identity = (row.get("kind"), row.get("entry_key"), row.get("context"))
                    if identity in seen:
                        fail(f"profile {profile['profile_id']}: duplicate row {identity!r}")
                    seen.add(identity)
                    q.validate_capability_row(row, profile, expected_map, root,
                                              schema_validator=capability_validator)
                    rows.append(row)
            if seen != set(expected_map):
                missing = sorted(set(expected_map) - seen)
                extra = sorted(seen - set(expected_map))
                fail(
                    f"profile {profile['profile_id']}: membership mismatch; "
                    f"missing={missing[:4]!r} extra={extra[:4]!r}"
                )
            attempts = []
            for group in summary.get("workflow_observations", []):
                evidence_root, path, index = _open_evidence_group(root, group)
                items, artifacts = _workflow_document(path, evidence_root, profile, expected_rows)
                if index != _evidence_index(artifacts):
                    fail("published workflow references differ from the original card")
                attempts.extend(items)
            workflow_observations[profile_id] = [card for card, _ in attempts]
            if attempts:
                row_map = {row["entry_key"]: row for row in rows
                           if row["kind"] == "workflow" and row["context"] == "default"}
                for row in q.aggregate_workflow_rows(attempts):
                    if _row_evidence_content(row_map[row["entry_key"]]) != _row_evidence_content(row):
                        fail(f"profile {profile_id}: workflow aggregate does not match its original attempts")
            compositions = []
            for group in summary.get("composition_runs", []):
                evidence_root, path, index = _open_evidence_group(root, group)
                record, artifacts = _composition_document(path, evidence_root, profile)
                if index != _evidence_index(artifacts):
                    fail("published composition references differ from the original run")
                compositions.append(record)
            composition_runs[profile_id] = compositions
            gaps = q.collection_gaps(inventory)
            report = q.profile_report(
                profile,
                expected_rows,
                rows,
                inventory_checked=summary["inventory_checked"],
                opaque_gaps=gaps,
            )
            if report["counts"] != summary["counts"]:
                fail(f"profile {profile['profile_id']}: status total mismatch")
            if sum(report["counts"].values()) != shard_total:
                fail(f"profile {profile['profile_id']}: shard rows do not sum to status counts")
            if report["manual_dates_utc"] != summary["manual_dates_utc"]:
                fail(f"profile {profile['profile_id']}: manual date list mismatch")
            if report["expected_entries"] != summary["discovery"]["expected_entries"]:
                fail(f"profile {profile['profile_id']}: expected entry count mismatch")
            if report["discovered_entries"] != summary["discovery"]["discovered_entries"]:
                fail(f"profile {profile['profile_id']}: discovered entry count mismatch")
            if report["opaque_gaps"] != summary["discovery"]["opaque_gaps"]:
                fail(f"profile {profile['profile_id']}: opaque gap count mismatch")
            if report["composition"] != summary["composition"]:
                fail(f"profile {profile['profile_id']}: composition counts mismatch")
            if report["required_contexts"] != summary["reachability"]["required_contexts"]:
                fail(f"profile {profile['profile_id']}: required context count mismatch")
            if report["route_reachable"] != summary["reachability"]["reachable_contexts"]:
                fail(f"profile {profile['profile_id']}: reachable context count mismatch")
            if report["coverage"] != summary["coverage"]:
                fail(
                    f"profile {profile['profile_id']}: coverage label {summary['coverage']} "
                    f"does not match recomputed {report['coverage']}"
                )
            if summary["complete_reachability"] != report["complete_reachability"]:
                fail(f"profile {profile['profile_id']}: reachability flag mismatch")
            for log in summary["logs"]:
                q.verify_file(root, log, "profile log")
            total_rows += shard_total
        for group in target_summary.get("native_runs", []):
            evidence_root, path, index = _open_evidence_group(root, group)
            attempts, artifacts = _native_document(path, evidence_root)
            if index != _evidence_index(artifacts):
                fail("published native references differ from the original attempt")
            for run in attempts:
                _check_native_attempt(run, target_profiles, target=target,
                                      build_version=manifest["build_version"], commit=manifest["commit"])
            native_runs[target].extend(attempts)
        if status == "untested" and native_runs[target]:
            fail(f"target {target}: an untested slot contains native attempts")
        _check_restart_links(native_runs[target])

    summary_path = root / "summary.json"
    if summary_path.is_file():
        summary = q.load_json(summary_path)
        if summary.get("total_expected_contexts") != total_rows:
            fail("summary total_expected_contexts does not match shard rows")
        if summary.get("total_passed_contexts") != sum(
            item["counts"]["passed"]
            for target in manifest["targets"].values()
            for item in target["profiles"]
        ):
            fail("summary total_passed_contexts does not match manifest counts")
        for target, details in summary.get("targets", {}).items():
            if "native_attempts" in details and details["native_attempts"] != len(native_runs[target]):
                fail(f"summary {target}: native attempt count does not match the manifest")
    return {
        "manifest": manifest,
        "profiles": total_profiles,
        "rows": total_rows,
        "trust": "pinned" if trusted else "bundle-local",
        "native_runs": native_runs,
        "workflow_observations": workflow_observations,
        "composition_runs": composition_runs,
    }


def check_membership(bundle_dir: Path | str, **kwargs: Any) -> dict[str, Any]:
    """Public alias used by the offline 125,432-action sharding test."""

    return verify_bundle(bundle_dir, **kwargs)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("native-evidence"),
                        help="Coverage source directory (see load_source)")
    parser.add_argument("--output", type=Path, default=Path("dist/coverage"))
    parser.add_argument("--contexts", type=Path, default=q.DEFAULT_CONTEXTS)
    parser.add_argument("--release-root", type=Path, default=q.ROOT)
    parser.add_argument("--shard-rows", type=int, default=q.SHARD_ROWS_LIMIT)
    parser.add_argument("--check", action="store_true",
                         help="Verify an existing bundle instead of generating one")
    parser.add_argument("--collect", action="store_true",
                        help="Write source.json from the original files in --input")
    parser.add_argument("--binary", type=Path, help="Executable actually run; verify capture identity for --collect")
    parser.add_argument("--commit", help="Build commit for --collect (defaults to the executable's base commit)")
    parser.add_argument("--build-version", help="Build version for --collect (defaults to the executable version)")
    parser.add_argument("--trusted-contexts", type=Path,
                        help="Pinned checked-in required-context data for --check")
    parser.add_argument("--trusted-release", type=Path,
                        help="Pinned checked-in release inventory/contexts for --check")
    args = parser.parse_args(argv)
    if args.check and args.collect:
        parser.error("--check and --collect are mutually exclusive")
    try:
        if args.collect:
            path = collect_source(args.input, binary=args.binary, commit=args.commit, build_version=args.build_version)
            print(f"Captured coverage source: {path}")
        elif args.check:
            result = verify_bundle(
                args.output,
                contexts_path=args.trusted_contexts,
                trusted_release=args.trusted_release,
            )
            print(
                f"Verified coverage bundle ({result['trust']} trust): "
                f"{result['rows']} rows in {result['profiles']} profile(s)."
            )
        else:
            manifest, summary = assemble_bundle(
                args.input,
                args.output,
                contexts_path=args.contexts,
                release_root=args.release_root,
                max_records=args.shard_rows,
            )
            print(
                f"Generated coverage bundle for {manifest['build_version']} at {args.output}: "
                f"{summary['total_passed_contexts']}/{summary['total_expected_contexts']} contexts passed."
            )
        return 0
    except (q.QualificationError, CoverageError) as error:
        print(f"build-coverage: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
