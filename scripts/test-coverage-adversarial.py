#!/usr/bin/env python3
"""Adversarial offline checks for the EVD-01 producer and EVD-03 verifier.

The suite runs the real ``scripts/qualification.py`` and
``scripts/build-coverage.py``. Checked-in fixtures supply inventories,
required contexts and fixture-bundle bytes only; evidence rows, observations,
mutations and the 125,432-entry inventory are generated here.

A schema-valid fixture never becomes a passing native row. Every ``passed``
row needs fresh procedure/log bytes for that exact cell and the verifier must
reject a pass without an independent observation.

Run with: python3 scripts/test-coverage-adversarial.py
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import traceback


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/coverage-adversarial"
QUALIFICATION = ROOT / "scripts/qualification.py"
BUILD_COVERAGE = ROOT / "scripts/build-coverage.py"
CONTEXTS = FIXTURES / "contexts-adversarial.json"
CONTEXTS_VERIFIED = FIXTURES / "contexts-verified.json"
CONTEXTS_EMPTY = FIXTURES / "contexts-empty.json"

TARGETS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "aarch64-apple-darwin",
)
TARGET = TARGETS[0]
STATUSES = ("passed", "failed", "blocked", "untested", "unsupported", "reopened")
COMMIT = "b" * 40
COMMIT_NEW = "c" * 40
CAPTURED = "2026-01-01T12:00:00Z"
CAPTURED_OBSERVED = "2026-01-01T11:55:00Z"
SHA_ZERO = "0" * 64


class Failure(AssertionError):
    """A semantic expectation failed."""


def require(condition, message):
    if not condition:
        raise Failure(message)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_digest(value) -> str:
    return sha256_bytes(canonical_bytes(value))


def read_bytes(path) -> bytes:
    return Path(path).read_bytes()


def digest_file(path) -> str:
    return sha256_bytes(read_bytes(path))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True,
                               allow_nan=False) + "\n", encoding="utf-8")


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = b"".join(canonical_bytes(row) + b"\n" for row in rows)
    path.unlink(missing_ok=True)
    path.write_bytes(payload)


def replace_text(path, value):
    path = Path(path)
    path.unlink(missing_ok=True)
    path.write_text(value, encoding="utf-8")


def record(root, relative):
    path = Path(root) / relative
    require(path.is_file(), f"missing referenced file {relative}")
    data = read_bytes(path)
    return {"path": relative, "bytes": len(data), "sha256": sha256_bytes(data)}


def check_record(root, reference, label):
    path = Path(root) / reference["path"]
    require(path.is_file(), f"{label}: missing {reference['path']}")
    data = read_bytes(path)
    require(len(data) == reference["bytes"], f"{label}: byte length mismatch for {reference['path']}")
    require(sha256_bytes(data) == reference["sha256"], f"{label}: digest mismatch for {reference['path']}")
    return data


def run_module(module, *arguments, expect_success=True, timeout=1200):
    command = [sys.executable, str(module), *(str(argument) for argument in arguments)]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if expect_success and completed.returncode != 0:
        raise Failure(
            f"{module.name} failed with {completed.returncode}\n"
            f"command: {' '.join(command)}\nstdout:\n{completed.stdout[-4000:]}\n"
            f"stderr:\n{completed.stderr[-8000:]}"
        )
    if not expect_success and completed.returncode == 0:
        raise Failure(
            f"{module.name} accepted invalid input\ncommand: {' '.join(command)}\n"
            f"stdout:\n{completed.stdout[-4000:]}"
        )
    return completed


def clone_tree(source, destination):
    shutil.copytree(source, destination, copy_function=os.link)


# ---------------------------------------------------------------------------
# Producer (qualification.py)


# ---------------------------------------------------------------------------
# Producer (qualification.py)


def provider_fingerprint(provider_id, version):
    return canonical_digest({"id": provider_id, "version": version})


def stock_providers(sws_material="sws-absent-default"):
    return [
        {"id": "reaper", "version": "7.86/fixture", "availability": "runtime_export",
         "fingerprint": provider_fingerprint("reaper", "7.86/fixture")},
        {"id": "sws", "version": None, "availability": "absent",
         "fingerprint": sha256_bytes(sws_material.encode("utf-8"))},
    ]


def run_producer(base, *, inventory, fixture, profile_kind, providers=(), contexts=CONTEXTS,
                 commit=COMMIT, captured=CAPTURED, expect_success=True):
    out = Path(base) / f"producer-{profile_kind}"
    arguments = [
        "--inventory", FIXTURES / inventory,
        "--fixture-bundle", FIXTURES / "fixtures" / fixture,
        "--target", TARGET,
        "--os-version", "Fixture OS 1.0",
        "--reaper-build", "7.86/fixture",
        "--lua-version", "Lua 5.4",
        "--bridge-version", "0.1.5",
        "--commit", commit,
        "--profile-kind", profile_kind,
        "--captured-utc", captured,
        "--contexts", Path(contexts),
        "--output", out,
    ]
    for item in providers:
        arguments.extend(["--provider", f"{item['id']}={item['version']}"])
    run_module(QUALIFICATION, *arguments, expect_success=expect_success)
    if not expect_success:
        return out, None, None
    profile = json.loads((out / "profile.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in
            (out / "entries-00001.jsonl").read_text(encoding="utf-8").splitlines() if line]
    return out, profile, rows


def expected_profile_id(profile):
    seed = [
        profile["target"],
        profile["os_version"],
        profile["reaper_build"],
        profile["lua_version"],
        profile["bridge_version"],
        profile["commit"],
        profile["inventory"]["sha256"],
        profile["fixture_bundle"]["sha256"],
    ]
    return sha256_bytes(json.dumps(seed, ensure_ascii=False,
                                   separators=(",", ":")).encode("utf-8"))


# ---------------------------------------------------------------------------
# Coverage source (build-coverage.py)


def default_variant(profile_kind="stock", fixture="stock.json", providers=None):
    return {
        "profile_kind": profile_kind,
        "target": TARGET,
        "inventory": "inventories/partial.json",
        "fixture_bundle": f"fixtures/{fixture}",
        "providers": stock_providers() if providers is None else providers,
        "captured_utc": CAPTURED,
    }


def make_source(base, *, inventory="inventory-partial.json", fixture="stock.json",
                providers=None, profile_kind="stock", commit=COMMIT,
                contexts=CONTEXTS, variant_extra=None, source_extra=None,
                name="source"):
    source = Path(base) / name
    source.mkdir(parents=True, exist_ok=True)
    (source / "inventories").mkdir(exist_ok=True)
    (source / "fixtures").mkdir(exist_ok=True)
    shutil.copyfile(FIXTURES / inventory, source / "inventories/partial.json")
    shutil.copyfile(FIXTURES / "fixtures" / fixture, source / "fixtures/stock.json")
    variant = default_variant(profile_kind=profile_kind, fixture=fixture, providers=providers)
    variant["inventory"] = "inventories/partial.json"
    variant["fixture_bundle"] = "fixtures/stock.json"
    if variant_extra:
        variant.update(variant_extra)
    document = {
        "schema_version": 1,
        "target": TARGET,
        "os_version": "Fixture OS 1.0",
        "commit": commit,
        "build_version": "0.1.6-adversarial",
        "generated_utc": CAPTURED,
        "variants": [variant],
    }
    if source_extra:
        document.update(source_extra)
    write_json(source / "source.json", document)
    return source, document


def assemble(source, out, *, contexts=CONTEXTS, shard_rows=None, expect_success=True):
    arguments = ["--input", source, "--output", out, "--contexts", Path(contexts)]
    if shard_rows is not None:
        arguments.extend(["--shard-rows", shard_rows])
    run_module(BUILD_COVERAGE, *arguments, expect_success=expect_success)
    if not expect_success:
        return None, None
    manifest = json.loads((Path(out) / "coverage.json").read_text(encoding="utf-8"))
    summary = json.loads((Path(out) / "summary.json").read_text(encoding="utf-8"))
    return manifest, summary


def verify_artifact(out, *, expect_success=True):
    run_module(BUILD_COVERAGE, "--check", "--output", out, expect_success=expect_success)


def load_bundle(out):
    out = Path(out)
    manifest_path = out / "coverage.json"
    require(manifest_path.is_file(), "coverage.json is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    entries = []
    for target, target_summary in manifest["targets"].items():
        for profile_summary in target_summary.get("profiles", []):
            profile = json.loads(check_record(out, profile_summary["profile"], "profile"))
            rows = []
            for shard in profile_summary["shards"]:
                data = check_record(out, shard["file"], "shard")
                lines = data.decode("utf-8").splitlines()
                require(len(lines) == shard["records"],
                        f"shard {shard['file']['path']} record count mismatch")
                rows.extend(json.loads(line) for line in lines)
            entries.append({
                "target": target,
                "profile": profile,
                "summary": profile_summary,
                "rows": rows,
            })
    return {"manifest": manifest, "summary": summary, "entries": entries, "root": out}


def single_entry(bundle):
    require(len(bundle["entries"]) == 1, f"expected one profile, found {len(bundle['entries'])}")
    return bundle["entries"][0]


def row_key(row):
    return (row["kind"], row["entry_key"], row["context"])


def status_counts(rows):
    counts = {status: 0 for status in STATUSES}
    for row in rows:
        counts[row["status"]] += 1
    return counts


def summary_for(bundle, profile_id):
    entry = next((entry for entry in bundle["summary"]["profiles"]
                  if entry["profile_id"] == profile_id), None)
    require(entry is not None, f"summary.json has no profile {profile_id}")
    return entry


# ---------------------------------------------------------------------------
# Observations


BASE_SPECS = (
    {"kind": "api", "entry_key": "reaper.GetTrack", "context": "default",
     "status": "passed", "route": "generated_call", "readback": "host_probe"},
    {"kind": "action", "entry_key": "00000:0000000001", "context": "default",
     "status": "passed", "route": "section_action", "readback": "file_inspection"},
    {"kind": "action", "entry_key": "00001:0000000001", "context": "default",
     "status": "passed", "route": "section_action", "readback": "file_inspection"},
    {"kind": "provider", "entry_key": "sws", "context": "default",
     "status": "blocked", "route": "none",
     "prerequisite": ("sws", "provider", "missing")},
    {"kind": "tool", "entry_key": "inspect_tracks", "context": "default",
     "status": "passed", "route": "domain_tool", "readback": "host_probe"},
    {"kind": "workflow", "entry_key": "WF.TRACK.01", "context": "default",
     "status": "blocked", "route": "domain_tool",
     "prerequisite": ("loopback", "audio_device", "missing")},
    {"kind": "composition", "entry_key": "COMP.01", "context": "default",
     "status": "passed", "route": "domain_tool", "readback": "ui_observation"},
)


def evidence(source, directory, suffix, content):
    payload = content.encode("utf-8")
    name = sha256_bytes(payload) + suffix
    relative = f"{directory}/{name}"
    path = Path(source) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_bytes(payload)
    return {"path": relative, "bytes": len(payload), "sha256": sha256_bytes(payload)}


def build_observation_row(source, template, spec):
    row = json.loads(json.dumps(template))
    row["status"] = spec["status"]
    row["route"] = spec.get("route", row["route"])
    row["reason"] = spec.get("reason", f"Adversarial fixture {spec['status']} row.")
    prerequisites = []
    if spec.get("prerequisite"):
        identifier, kind, availability = spec["prerequisite"]
        prerequisites.append({"id": identifier, "kind": kind,
                              "detail": f"Fixture prerequisite {identifier}",
                              "availability": availability})
    row["prerequisites"] = prerequisites
    if "readbacks" in spec:
        row["readbacks"] = spec["readbacks"]
    elif spec.get("omit_readbacks"):
        row["readbacks"] = []
    elif spec.get("readback"):
        expected = spec.get("expected", f"{spec['kind']}:{spec['entry_key']}:{spec['context']}")
        observed = spec.get("observed", expected)
        label = f"{spec['kind']}:{spec['entry_key']}:{spec['context']}:{spec['status']}"
        procedure = evidence(source, "procedures", ".md",
                             f"# Procedure\n\nCell {label}\nExpected: {expected}\n")
        log = evidence(source, "logs", ".log",
                       f"cell={label}\nmethod={spec['readback']}\nexpected={expected}\nobserved={observed}\n")
        row["readbacks"] = [{
            "method": spec["readback"],
            "procedure": procedure,
            "expected": expected,
            "observed": observed,
            "log": log,
            "observed_utc": spec.get("observed_utc", CAPTURED_OBSERVED),
        }]
    else:
        row["readbacks"] = []
    if "supersedes_sha256" in spec:
        row["supersedes_sha256"] = spec["supersedes_sha256"]
    return row


def write_observations(source, document, rows, name="observations/stock.jsonl"):
    write_jsonl(Path(source) / name, rows)
    document["variants"][0]["observations"] = [name]
    write_json(Path(source) / "source.json", document)


def observed_source(base, *, specs=BASE_SPECS, inventory="inventory-partial.json",
                    contexts=CONTEXTS, fixture="stock.json", providers=None,
                    profile_kind="stock", commit=COMMIT, variant_extra=None,
                    source_extra=None, name="source", observation_mutator=None):
    source, document = make_source(base, inventory=inventory, contexts=contexts,
                                   fixture=fixture, providers=providers,
                                   profile_kind=profile_kind, commit=commit,
                                   variant_extra=variant_extra,
                                   source_extra=source_extra, name=name)
    denominator_out = Path(base) / "denominator"
    assemble(source, denominator_out, contexts=contexts)
    denominator = load_bundle(denominator_out)
    entry = single_entry(denominator)
    templates = {row_key(row): row for row in entry["rows"]}
    observed = []
    for spec in specs:
        key = (spec["kind"], spec["entry_key"], spec["context"])
        require(key in templates, f"denominator has no row for {key}")
        observed.append(build_observation_row(source, templates[key], spec))
    if observation_mutator:
        observed = observation_mutator(observed)
    write_observations(source, document, observed)
    out = Path(base) / "out"
    manifest, summary = assemble(source, out, contexts=contexts)
    return {
        "source": source,
        "document": document,
        "out": out,
        "manifest": manifest,
        "summary": summary,
        "bundle": load_bundle(out),
        "templates": templates,
        "observations": observed,
    }


# ---------------------------------------------------------------------------
# Expected bundle checks


def inventory_entry_count(source):
    inventory = json.loads((Path(source) / "inventories/partial.json").read_text(encoding="utf-8"))
    return (len(inventory["catalogs"]["apis"]) + len(inventory["catalogs"]["actions"]) +
            len(inventory["catalogs"]["extensions"]))


def check_manifest_shape(manifest):
    require(manifest.get("schema_version") == 1, "coverage.json schema_version must be 1")
    require(set(manifest.get("targets", {})) == set(TARGETS), "coverage.json must carry every target")
    require(len(manifest.get("commit", "")) == 40, "coverage.json commit is missing")
    for target, target_summary in manifest["targets"].items():
        require(target_summary.get("native_status") in ("measured", "blocked", "untested"),
                f"invalid native_status for {target}")
        require(isinstance(target_summary.get("reason"), str) and target_summary["reason"],
                f"missing target reason for {target}")
        profiles = target_summary.get("profiles")
        require(isinstance(profiles, list), f"missing profiles list for {target}")
        if target_summary["native_status"] == "measured":
            require(profiles, f"measured target {target} has no profiles")
        else:
            require(profiles == [], f"{target_summary['native_status']} target {target} carries profiles")


def check_profile_shape(bundle):
    entry = single_entry(bundle)
    profile = entry["profile"]
    summary = entry["summary"]
    rows = entry["rows"]
    root = bundle["root"]
    check_record(root, summary["profile"], "profile")
    require(summary["profile"]["path"] == f"profiles/{profile['profile_id']}/profile.json",
            "Profile path is not canonical")
    require(profile["profile_id"] == expected_profile_id(profile),
            "Producer profile_id is not canonical")
    check_record(root, profile["inventory"], "inventory")
    check_record(root, profile["fixture_bundle"], "fixture bundle")
    require(summary["counts"] == status_counts(rows), "Manifest counts disagree with rows")
    require(sum(summary["counts"].values()) == len(rows), "Status counts do not sum to rows")
    require(summary["reachability"]["required_contexts"] == len(rows),
            "required_contexts disagrees with rows")
    reachable = sum(1 for row in rows if row["route"] != "none")
    require(summary["reachability"]["reachable_contexts"] == reachable,
            "reachable_contexts disagrees with routed rows")
    require(summary["discovery"]["expected_entries"] ==
            len({(row["kind"], row["entry_key"]) for row in rows}),
            "expected_entries disagrees with distinct denominator entries")
    discovered = len({(row["kind"], row["entry_key"]) for row in rows if row["route"] != "none"})
    require(summary["discovery"]["discovered_entries"] == discovered,
            "discovered_entries disagrees with routed rows")
    composition = [row for row in rows if row["kind"] == "composition"]
    require(summary["composition"] == {
        "required_scenarios": len(composition),
        "passed_scenarios": sum(1 for row in composition if row["status"] == "passed"),
    }, "composition counts disagree")
    manual = sorted({readback["observed_utc"] for row in rows for readback in row["readbacks"]
                     if readback["method"] in ("ui_observation", "hardware_measurement")})
    require(summary["manual_dates_utc"] == manual,
            f"manual_dates_utc {summary['manual_dates_utc']} != {manual}")
    for log in summary["logs"]:
        check_record(root, log, "log")
    referenced = {readback["log"]["path"] for row in rows for readback in row["readbacks"]}
    require(referenced <= {log["path"] for log in summary["logs"]},
            "A readback log is missing from the manifest logs list")
    for profile_log in profile.get("providers", []):
        require(profile_log["fingerprint"], "Provider fingerprint is missing")
    keys = [(row["profile_id"], row["inventory_revision"], row["kind"],
             row["entry_key"], row["context"]) for row in rows]
    require(keys == sorted(keys), "Rows are not sorted by the full key")
    return entry


def check_shards(bundle):
    entry = single_entry(bundle)
    root = bundle["root"]
    total = 0
    rows = entry["rows"]
    for shard in entry["summary"]["shards"]:
        require(1 <= shard["records"] <= 4096, "Shard record count out of range")
        data = check_record(root, shard["file"], "shard")
        lines = data.decode("utf-8").splitlines()
        require(len(lines) == shard["records"], "Shard record count mismatch")
        for line in lines:
            require(len(line.encode("utf-8")) + 1 <= 1024 * 1024, "Serialized row exceeds 1 MiB")
        total += len(lines)
    require(total == len(rows), "Shard rows do not sum to profile rows")
    require(len(entry["summary"]["shards"]) <= 8192, "Profile exceeds 8192 shards")
    return rows


def assert_status_rows(entry, expected):
    actual = status_counts(entry["rows"])
    require(actual == expected, f"status totals {actual} != {expected}")


def assert_ratio(bundle, expected_ratio):
    entry = single_entry(bundle)
    summary = summary_for(bundle, entry["profile"]["profile_id"])
    ratio = summary["passed_ratio"]
    if expected_ratio is None:
        require(ratio is None, f"Empty denominator reported ratio {ratio!r}, not null")
    else:
        require(isinstance(ratio, (int, float)) and math.isclose(ratio, expected_ratio, rel_tol=1e-9),
                f"passed_ratio {ratio!r} != {expected_ratio!r}")


# ---------------------------------------------------------------------------
# Published-bundle mutation


def mutate_published(bundle_dir, *, profile_mutator=None, rows_mutator=None, refresh=False):
    root = Path(bundle_dir)
    manifest = json.loads((root / "coverage.json").read_text(encoding="utf-8"))
    for target_summary in manifest["targets"].values():
        for profile_summary in target_summary.get("profiles", []):
            if profile_mutator:
                path = root / profile_summary["profile"]["path"]
                profile = json.loads(path.read_text(encoding="utf-8"))
                profile_mutator(profile)
                write_json(path, profile)
                profile_summary["profile"] = record(root, profile_summary["profile"]["path"])
            if rows_mutator is not None or refresh:
                for shard in profile_summary["shards"]:
                    path = root / shard["file"]["path"]
                    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
                    result = rows_mutator(rows) if rows_mutator else None
                    if result is not None:
                        rows = result
                    write_jsonl(path, rows)
                    shard["file"] = record(root, shard["file"]["path"])
                    shard["records"] = len(rows)
    write_json(root / "coverage.json", manifest)
    return manifest


def first_row(rows, kind, entry_key, context=None):
    for row in rows:
        if row["kind"] == kind and row["entry_key"] == entry_key and (
                context is None or row["context"] == context):
            return row
    raise Failure(f"published bundle has no row for {kind} {entry_key} {context}")


def expect_check_reject(label, out):
    verify_artifact(out, expect_success=False)


# ---------------------------------------------------------------------------
# Tests

RESULTS = []


def test(name):
    def decorator(function):
        RESULTS.append((name, function))
        return function
    return decorator


def require_modules():
    missing = [path for path in (QUALIFICATION, BUILD_COVERAGE) if not path.is_file()]
    if missing:
        print("Coverage evidence interface is not implemented yet.")
        print("Missing:", ", ".join(str(path.relative_to(ROOT)) for path in missing))
        raise SystemExit(2)


@test("producer emits canonical stock, extension and custom profiles")
def producer_variants(tmp):
    stock_out, stock, stock_rows = run_producer(
        tmp, inventory="inventory-partial.json", fixture="stock.json", profile_kind="stock")
    extension_out, extension, extension_rows = run_producer(
        tmp, inventory="inventory-partial.json", fixture="extensions.json",
        profile_kind="extensions", providers=[
            {"id": "reaper", "version": "7.86/fixture"},
            {"id": "sws", "version": "2.14.0.7"},
        ])
    custom_out, custom, custom_rows = run_producer(
        tmp, inventory="inventory-partial.json", fixture="custom.json",
        profile_kind="custom", providers=[
            {"id": "reaper", "version": "7.86/fixture"},
            {"id": "custom-actions", "version": "1"},
        ])
    profiles = [stock, extension, custom]
    require(len({profile["profile_id"] for profile in profiles}) == 3,
            "Variant profiles did not receive distinct canonical ids")
    for profile in profiles:
        require(profile["inventory"]["path"] == "inventory-partial.json",
                f"Inventory path is not its basename: {profile['inventory']['path']!r}")
        require(profile["fixture_bundle"]["path"] ==
                {"stock": "stock.json", "extensions": "extensions.json",
                 "custom": "custom.json"}[profile["profile_kind"]],
                "Fixture bundle path is not its basename")
        require(profile["inventory_revision"] == "{AAAAAAAA-0000-0000-0000-000000000001}",
                "inventory_revision was not read from the artifact")
        require(profile["target"] == TARGET and profile["os_family"] == "linux" and
                profile["native_arch"] == "x86_64", "Target family metadata changed")
        require(profile["captured_utc"] == CAPTURED, "captured_utc changed")
        require(profile["inventory"] == record(FIXTURES, profile["inventory"]["path"]),
                "Inventory file record is not byte/digest accurate")
        require(profile["fixture_bundle"] == record(FIXTURES / "fixtures",
                                                    profile["fixture_bundle"]["path"]),
                "Fixture file record is not byte/digest accurate")
        require(profile["profile_id"] == expected_profile_id(profile),
                "profile_id is not the canonical digest")
        require(profile["commit"] == COMMIT, "commit changed")
    require(len(stock_rows) == 11, f"Stock denominator has {len(stock_rows)} rows, expected 11")
    require(len({(row["kind"], row["entry_key"]) for row in stock_rows}) == 10,
            "Stock denominator has the wrong distinct entry count")
    action_rows = [row for row in stock_rows if row["kind"] == "action"]
    require({(row["entry_key"], row["context"]) for row in action_rows} == {
        ("00000:0000000001", "default"),
        ("00001:0000000001", "default"),
        ("00001:0000000001", "alternate_main"),
    }, "Section-local action contexts were not preserved")
    reaper = next(item for item in stock["providers"] if item["id"] == "reaper")
    require(reaper["fingerprint"] == provider_fingerprint("reaper", "7.86/fixture"),
            "Producer did not measure the reaper provider fingerprint")
    extension_sws = next(item for item in extension["providers"] if item["id"] == "sws")
    require(extension_sws["version"] == "2.14.0.7", "Extension provider version changed")


@test("producer reports an unmeasured provider version as null")
def producer_null_provider(tmp):
    source, document = make_source(tmp, providers=[
        {"id": "reaper", "version": "7.86/fixture", "availability": "runtime_export",
         "fingerprint": provider_fingerprint("reaper", "7.86/fixture")},
        {"id": "reaimgui", "version": None, "availability": "installed_only",
         "fingerprint": sha256_bytes(b"reaimgui-unmeasured")},
    ])
    out = Path(tmp) / "out"
    assemble(source, out)
    bundle = load_bundle(out)
    profile = single_entry(bundle)["profile"]
    reaimgui = next(item for item in profile["providers"] if item["id"] == "reaimgui")
    require(reaimgui["version"] is None, "An unmeasured provider version must stay null")
    require(reaimgui["availability"] == "installed_only", "Provider availability changed")


@test("verifier assembles a complete 11-context denominator with distinct sections")
def verifier_partial(tmp):
    built = observed_source(tmp)
    bundle = built["bundle"]
    check_manifest_shape(bundle["manifest"])
    entry = check_profile_shape(bundle)
    check_shards(bundle)
    require(entry["summary"]["coverage"] == "partial",
            "A profile with blocked/untested rows cannot be verified")
    assert_status_rows(entry, {"passed": 5, "failed": 0, "blocked": 2, "untested": 4,
                               "unsupported": 0, "reopened": 0})
    require(entry["summary"]["discovery"]["expected_entries"] == 10,
            "Distinct inventory entry count must be 10")
    require(entry["summary"]["reachability"] == {"required_contexts": 11,
                                                 "reachable_contexts": 6},
            f"Unexpected reachability {entry['summary']['reachability']}")
    require(entry["summary"]["composition"] == {"required_scenarios": 1,
                                                "passed_scenarios": 1},
            "Composition counts disagree")
    assert_ratio(bundle, 5.0 / 11.0)
    contexts_by_action = {(row["entry_key"], row["context"]) for row in entry["rows"]
                          if row["kind"] == "action"}
    require(contexts_by_action == {
        ("00000:0000000001", "default"),
        ("00001:0000000001", "default"),
        ("00001:0000000001", "alternate_main"),
    }, "Same-command actions in different sections were collapsed or lost a context")
    require(any(row["kind"] == "api" and row["entry_key"] == "reaper.MissingExport"
                for row in entry["rows"]),
            "An inventoried absent export lost its denominator row")
    # Rebuilding the same source must be deterministic.
    again = Path(tmp) / "again"
    assemble(built["source"], again)
    require(read_bytes(built["out"] / "coverage.json") == read_bytes(again / "coverage.json"),
            "coverage.json is not deterministic")
    require(read_bytes(built["out"] / "summary.json") == read_bytes(again / "summary.json"),
            "summary.json is not deterministic")


@test("verifier verifies only complete independently observed coverage")
def verifier_verified(tmp):
    built = observed_source(
        tmp, inventory="inventory-verified.json", contexts=CONTEXTS_VERIFIED,
        specs=({"kind": "api", "entry_key": "reaper.GetAppVersion", "context": "default",
                "status": "passed", "route": "generated_call", "readback": "host_probe"},))
    bundle = built["bundle"]
    check_manifest_shape(bundle["manifest"])
    entry = check_profile_shape(bundle)
    check_shards(bundle)
    require(entry["summary"]["coverage"] == "verified",
            f"Complete passed profile not verified: {entry['summary']['coverage']}")
    assert_status_rows(entry, {"passed": 1, "failed": 0, "blocked": 0, "untested": 0,
                               "unsupported": 0, "reopened": 0})
    require(entry["summary"]["discovery"] == {"expected_entries": 1, "discovered_entries": 1,
                                              "opaque_gaps": 0}, "Verified discovery counts disagree")
    require(entry["summary"]["reachability"] == {"required_contexts": 1,
                                                 "reachable_contexts": 1},
            "Verified reachability disagrees")
    require(entry["summary"]["composition"] == {"required_scenarios": 0,
                                                "passed_scenarios": 0},
            "Verified composition counts disagree")
    assert_ratio(bundle, 1.0)
    verify_artifact(built["out"])


@test("empty denominator assembles and reports no percentage")
def empty_denominator(tmp):
    source, document = make_source(tmp, inventory="inventory-empty.json",
                                   contexts=CONTEXTS_EMPTY, providers=[])
    out = Path(tmp) / "out"
    try:
        manifest, summary = assemble(source, out, contexts=CONTEXTS_EMPTY)
    except Failure as error:
        raise Failure(
            "an empty denominator must assemble and report passed_ratio null; "
            f"build-coverage failed closed instead: {error}"
        ) from None
    bundle = load_bundle(out)
    entry = single_entry(bundle)
    require(entry["summary"]["counts"] == {status: 0 for status in STATUSES},
            "Empty status counts must all be zero")
    require(entry["summary"]["reachability"]["required_contexts"] == 0,
            "Empty required_contexts must be zero")
    require(entry["summary"]["discovery"]["expected_entries"] == 0,
            "Empty expected_entries must be zero")
    assert_ratio(bundle, None)
    require(entry["summary"]["coverage"] == "partial",
            "An empty denominator cannot be verified")


@test("verifier rejects duplicate, missing, unknown and wrong-context rows")
def verifier_membership_errors(tmp):
    built = observed_source(tmp)
    seed = built["out"]

    def clone(name):
        destination = Path(tmp) / name
        clone_tree(seed, destination)
        return destination

    duplicate = clone("duplicate")
    mutate_published(duplicate, rows_mutator=lambda rows: rows + [rows[0]])
    expect_check_reject("duplicate", duplicate)

    missing = clone("missing")
    mutate_published(missing, rows_mutator=lambda rows: rows[:-1])
    expect_check_reject("missing", missing)

    unknown = clone("unknown")
    def add_unknown(rows):
        extra = json.loads(json.dumps(rows[0]))
        extra["entry_key"] = "reaper.NotInventoried"
        extra["context"] = "default"
        rows.append(extra)
        return rows
    mutate_published(unknown, rows_mutator=add_unknown)
    expect_check_reject("unknown", unknown)

    wrong_context = clone("wrong-context")
    def move_context(rows):
        first_row(rows, "action", "00001:0000000001", "alternate_main")["context"] = "editor"
        return rows
    mutate_published(wrong_context, rows_mutator=move_context)
    expect_check_reject("wrong-context", wrong_context)

    missing_context = clone("missing-context")
    def drop_alternate(rows):
        return [row for row in rows
                if not (row["kind"] == "action" and
                        row["entry_key"] == "00001:0000000001" and
                        row["context"] == "alternate_main")]
    mutate_published(missing_context, rows_mutator=drop_alternate)
    expect_check_reject("missing-context", missing_context)


@test("verifier rejects wrong profile, revision, hash, length, traversal and symlinks")
def verifier_profile_errors(tmp):
    built = observed_source(tmp)
    seed = built["out"]

    def clone(name):
        destination = Path(tmp) / name
        clone_tree(seed, destination)
        return destination

    profile_mismatch = clone("profile-mismatch")
    def bad_profile_id(rows):
        first_row(rows, "api", "reaper.GetTrack")["profile_id"] = "f" * 64
        return rows
    mutate_published(profile_mismatch, rows_mutator=bad_profile_id)
    expect_check_reject("profile-id", profile_mismatch)

    record_mismatch = clone("profile-record-mismatch")
    mutate_published(record_mismatch, profile_mutator=lambda profile:
                     profile.__setitem__("profile_id", "e" * 64))
    expect_check_reject("profile-record-id", record_mismatch)

    revision = clone("revision-mismatch")
    def bad_revision(rows):
        first_row(rows, "api", "reaper.GetTrack")["inventory_revision"] = "other-revision"
        return rows
    mutate_published(revision, rows_mutator=bad_revision)
    expect_check_reject("inventory-revision", revision)

    bad_hash = clone("inventory-hash")
    mutate_published(bad_hash, profile_mutator=lambda profile:
                     profile["inventory"].__setitem__("sha256", SHA_ZERO))
    expect_check_reject("inventory-hash", bad_hash)

    bad_length = clone("inventory-length")
    mutate_published(bad_length, profile_mutator=lambda profile:
                     profile["inventory"].__setitem__("bytes", profile["inventory"]["bytes"] + 1))
    expect_check_reject("inventory-length", bad_length)

    bad_fixture = clone("fixture-hash")
    mutate_published(bad_fixture, profile_mutator=lambda profile:
                     profile["fixture_bundle"].__setitem__("sha256", SHA_ZERO))
    expect_check_reject("fixture-hash", bad_fixture)

    outside = Path(tmp) / "outside-inventory.json"
    shutil.copyfile(FIXTURES / "inventory-partial.json", outside)

    traversal = clone("traversal")
    mutate_published(traversal, profile_mutator=lambda profile:
                     profile["inventory"].__setitem__("path", "../outside-inventory.json"))
    expect_check_reject("traversal", traversal)

    symlink = clone("symlink")
    (symlink / "inventories/escape.json").unlink(missing_ok=True)
    os.symlink(outside, symlink / "inventories/escape.json")
    def escape_inventory(profile):
        data = read_bytes(outside)
        profile["inventory"] = {"path": "inventories/escape.json", "bytes": len(data),
                                "sha256": sha256_bytes(data)}
    mutate_published(symlink, profile_mutator=escape_inventory)
    expect_check_reject("symlink", symlink)

    outside_log = Path(tmp) / "outside.log"
    outside_log.write_text("outside evidence\n", encoding="utf-8")
    log_symlink = clone("log-symlink")
    (log_symlink / "logs/escape.log").unlink(missing_ok=True)
    os.symlink(outside_log, log_symlink / "logs/escape.log")
    def escape_log(rows):
        data = read_bytes(outside_log)
        first_row(rows, "api", "reaper.GetTrack")["readbacks"][0]["log"] = {
            "path": "logs/escape.log", "bytes": len(data), "sha256": sha256_bytes(data)}
        return rows
    mutate_published(log_symlink, rows_mutator=escape_log)
    expect_check_reject("log-symlink", log_symlink)

    missing_log = clone("missing-log")
    publication = load_bundle(missing_log)
    log_path = first_row(publication["entries"][0]["rows"],
                         "api", "reaper.GetTrack")["readbacks"][0]["log"]["path"]
    (missing_log / log_path).unlink()
    expect_check_reject("missing-log", missing_log)

    bad_log = clone("bad-log")
    replace_text(bad_log / log_path, "tampered\n")
    expect_check_reject("bad-log", bad_log)


@test("verifier rejects a pass without an independent observation")
def verifier_independent_observation(tmp):
    built = observed_source(tmp)
    seed = built["out"]

    def clone(name):
        destination = Path(tmp) / name
        clone_tree(seed, destination)
        return destination

    no_readback = clone("passed-no-readback")
    def strip(rows):
        first_row(rows, "api", "reaper.GetTrack")["readbacks"] = []
        return rows
    mutate_published(no_readback, rows_mutator=strip)
    expect_check_reject("passed-no-readback", no_readback)

    observed_mismatch = clone("passed-observed-mismatch")
    def mismatch(rows):
        first_row(rows, "api", "reaper.GetTrack")["readbacks"][0]["observed"] = "Track 999"
        return rows
    mutate_published(observed_mismatch, rows_mutator=mismatch)
    expect_check_reject("passed-observed-mismatch", observed_mismatch)

    # A client transcript is a tool-call log, not an independent native readback.
    transcript = clone("passed-client-transcript")
    def tool_log(rows):
        first_row(rows, "api", "reaper.GetTrack")["readbacks"][0]["method"] = "client_transcript"
        return rows
    mutate_published(transcript, rows_mutator=tool_log)
    expect_check_reject("passed-client-transcript", transcript)

    blocked = clone("blocked-without-prerequisite")
    def no_prerequisite(rows):
        first_row(rows, "workflow", "WF.TRACK.01")["prerequisites"] = []
        return rows
    mutate_published(blocked, rows_mutator=no_prerequisite)
    expect_check_reject("blocked-without-prerequisite", blocked)


@test("dependency changes reopen exactly the affected cell")
def dependency_reopening(tmp):
    old = observed_source(tmp / "old")
    old_bundle = old["bundle"]
    old_entry = single_entry(old_bundle)
    old_profile = old_entry["profile"]
    old_rows = {row_key(row): row for row in old_entry["rows"]}
    old_sws = old_rows[("provider", "sws", "default")]
    old_counts = status_counts(old_entry["rows"])
    old_coverage_bytes = read_bytes(old["out"] / "coverage.json")

    source = Path(tmp) / "new-source"
    shutil.copytree(old["source"], source)
    shutil.copytree(old["out"], source / "previous", copy_function=os.link)
    document = json.loads((source / "source.json").read_text(encoding="utf-8"))
    document["variants"][0]["providers"] = stock_providers("sws-changed-fingerprint")
    document["variants"][0].pop("observations", None)
    document["previous"] = "previous"
    write_json(source / "source.json", document)
    out = Path(tmp) / "new-out"
    try:
        manifest, summary = assemble(source, out)
    except Failure as error:
        raise Failure(
            "carrying forward unchanged cells from the previous bundle failed. "
            "The previous rows still point at procedures/logs relative to the old "
            "published bundle, so the verifier must resolve and copy them from the "
            "previous bundle root, not the new source root.\n"
            f"{error}"
        ) from None
    new_bundle = load_bundle(out)
    new_entry = single_entry(new_bundle)
    require(new_entry["profile"]["profile_id"] == old_profile["profile_id"],
            "Provider-only change unexpectedly changed the profile id")
    new_rows = {row_key(row): row for row in new_entry["rows"]}
    require(new_rows[("provider", "sws", "default")]["status"] == "reopened",
            "Changed provider fingerprint did not reopen the provider cell")
    require(new_rows[("provider", "sws", "default")]["supersedes_sha256"] == canonical_digest(old_sws),
            "Reopened row did not bind the exact previous row digest")
    for key, row in new_rows.items():
        if key == ("provider", "sws", "default"):
            continue
        require(row["status"] == old_rows[key]["status"],
                f"Unchanged dependency {key} was reopened or lost its status")
        require("supersedes_sha256" not in row or row.get("supersedes_sha256") is None,
                f"Unchanged dependency {key} carries a stale digest")
    expected = dict(old_counts)
    expected["reopened"] = 1
    expected["blocked"] -= 1
    assert_status_rows(new_entry, expected)
    require(read_bytes(old["out"] / "coverage.json") == old_coverage_bytes,
            "The previous immutable bundle was modified")
    check_profile_shape(new_bundle)
    check_shards(new_bundle)

    # An observation from another profile is not inherited.
    inherited_source = Path(tmp) / "inherited-source"
    shutil.copytree(old["source"], inherited_source)
    inherited_doc = json.loads((inherited_source / "source.json").read_text(encoding="utf-8"))
    inherited_doc["commit"] = COMMIT_NEW
    inherited_doc["variants"][0]["commit"] = COMMIT_NEW
    inherited_doc["variants"][0]["captured_utc"] = "2026-01-02T12:00:00Z"
    write_json(inherited_source / "source.json", inherited_doc)
    inherited_out = Path(tmp) / "inherited-out"
    try:
        assemble(inherited_source, inherited_out)
    except Failure:
        pass
    else:
        bundle = load_bundle(inherited_out)
        rows = single_entry(bundle)["rows"]
        require(all(row["profile_id"] == single_entry(bundle)["profile"]["profile_id"]
                    for row in rows), "Inherited observation was accepted across profiles")
        raise Failure("An observation from another profile did not fail closed")

    # An added entry starts untested; a removed entry is reported and the old bundle is kept.
    changed_inventory = json.loads((FIXTURES / "inventory-partial.json").read_text(encoding="utf-8"))
    del changed_inventory["catalogs"]["apis"]["reaper.MissingExport"]
    changed_inventory["catalogs"]["apis"]["reaper.NewExport"] = json.loads(json.dumps(
        changed_inventory["catalogs"]["apis"]["reaper.GetTrack"]))
    changed_inventory["catalogs"]["apis"]["reaper.NewExport"]["name"] = "NewExport"
    for key, row in changed_inventory["catalogs"]["apis"].items():
        row["name"] = key.rsplit(".", 1)[1]
    changed_inventory["inventory"]["counts"]["apis"] = len(changed_inventory["catalogs"]["apis"])
    changed_inventory["qualification"]["counts"]["apis"] = len(changed_inventory["catalogs"]["apis"])
    changed_inventory["inventory"]["revision"] = "{CCCCCCCC-0000-0000-0000-000000000001}"
    changed_inventory["qualification"]["revision"] = changed_inventory["inventory"]["revision"]
    changed_source = Path(tmp) / "changed-source"
    shutil.copytree(old["source"], changed_source)
    write_json(changed_source / "inventories/partial.json", changed_inventory)
    changed_doc = json.loads((changed_source / "source.json").read_text(encoding="utf-8"))
    changed_doc.pop("observations", None)
    changed_doc["variants"][0].pop("observations", None)
    changed_doc["previous"] = "previous"
    write_json(changed_source / "source.json", changed_doc)
    shutil.copytree(old["out"], changed_source / "previous", copy_function=os.link)
    changed_out = Path(tmp) / "changed-out"
    assemble(changed_source, changed_out)
    changed_bundle = load_bundle(changed_out)
    changed_entry = single_entry(changed_bundle)
    changed_rows = {row_key(row): row for row in changed_entry["rows"]}
    require(changed_rows[("api", "reaper.NewExport", "default")]["status"] == "untested",
            "An added inventory entry must start untested")
    require(("api", "reaper.MissingExport", "default") not in changed_rows,
            "A removed inventory entry retained a current row")
    changed_summary = summary_for(changed_bundle, changed_entry["profile"]["profile_id"])
    removed = changed_summary.get("removed", [])
    require(any(item.get("entry_key") == "reaper.MissingExport" for item in removed),
            "The removed entry was not reported in the profile diff")
    require(read_bytes(old["out"] / "coverage.json") == old_coverage_bytes,
            "The old bundle changed while processing a new inventory")


@test("125432-entry inventory crosses shard boundaries with exact membership")
def large_inventory(tmp):
    count = 125432
    source = Path(tmp) / "source"
    source.mkdir()
    (source / "inventories").mkdir()
    (source / "fixtures").mkdir()
    shutil.copyfile(FIXTURES / "fixtures/stock.json", source / "fixtures/stock.json")
    actions = {}
    for index in range(1, count + 1):
        actions[f"00000:{index:010d}"] = {
            "section_id": 0, "section_name": "Main", "command_id": index,
            "name": f"Bulk command {index}", "named_command": f"_RS_BULK_{index}",
            "context": "main",
        }
    revision = "{BBBBBBBB-0000-0000-0000-000000000001}"
    inventory = {
        "schema_version": 1,
        "inventory": {
            "revision": revision, "previous_revision": None,
            "captured_unix_ms": 1767268800000, "reaper_build": "7.86/fixture",
            "platform": "Linux x86_64", "architecture": "x86_64",
            "lua_version": "Lua 5.4", "bridge_version": "0.1.5",
            "counts": {"apis": 0, "actions": count, "extensions": 0},
        },
        "catalogs": {"apis": {}, "actions": actions, "extensions": {}},
        "qualification": {
            "revision": revision, "reaper_build": "7.86/fixture", "platform": "Linux x86_64",
            "architecture": "x86_64", "lua_version": "Lua 5.4", "bridge_version": "0.1.5",
            "counts": {"apis": 0, "actions": count, "extensions": 0},
            "providers": [], "manifests": [], "manifest_errors": [],
        },
        "help": None,
    }
    write_json(source / "inventories/partial.json", inventory)
    write_json(source / "source.json", {
        "schema_version": 1, "target": TARGET, "os_version": "Fixture OS 1.0",
        "commit": COMMIT, "build_version": "0.1.6-adversarial", "generated_utc": CAPTURED,
        "variants": [{
            "profile_kind": "stock", "target": TARGET,
            "inventory": "inventories/partial.json",
            "fixture_bundle": "fixtures/stock.json", "providers": [],
            "captured_utc": CAPTURED,
        }],
    })
    out = Path(tmp) / "out"
    manifest, summary = assemble(source, out, contexts=CONTEXTS_EMPTY)
    bundle = load_bundle(out)
    entry = single_entry(bundle)
    shards = entry["summary"]["shards"]
    require(len(shards) == math.ceil(count / 4096),
            f"Expected {math.ceil(count / 4096)} shards, found {len(shards)}")
    require(sum(shard["records"] for shard in shards) == count, "Large shard totals disagree")
    require(all(1 <= shard["records"] <= 4096 for shard in shards),
            "Large shard record range is invalid")
    require([shard["records"] for shard in shards[:-1]] == [4096] * (len(shards) - 1),
            "Non-final large shards must be full")
    require(shards[-1]["records"] == count - 4096 * (len(shards) - 1),
            "Final large shard size disagrees")
    assert_status_rows(entry, {"passed": 0, "failed": 0, "blocked": 0, "untested": count,
                               "unsupported": 0, "reopened": 0})
    require(entry["summary"]["discovery"]["expected_entries"] == count,
            "Large expected_entries disagrees")
    require(entry["summary"]["reachability"] == {"required_contexts": count,
                                                 "reachable_contexts": 0},
            "Large reachability disagrees")
    assert_ratio(bundle, 0.0)

    # Missing a row on a shard boundary fails membership.
    missing = Path(tmp) / "missing-boundary"
    clone_tree(out, missing)
    shard = missing / "profiles" / entry["profile"]["profile_id"] / "entries-00002.jsonl"
    lines = shard.read_text(encoding="utf-8").splitlines()
    replace_text(shard, "\n".join(lines[1:]) + "\n")
    mutate_published(missing, refresh=True)  # refresh the shard record after the edit
    expect_check_reject("large-missing-boundary", missing)

    # A duplicate across shard boundaries fails membership.
    duplicate = Path(tmp) / "duplicate-boundary"
    clone_tree(out, duplicate)
    second = duplicate / "profiles" / entry["profile"]["profile_id"] / "entries-00002.jsonl"
    last = duplicate / "profiles" / entry["profile"]["profile_id"] / "entries-00031.jsonl"
    first_line = second.read_text(encoding="utf-8").splitlines()[0]
    replace_text(last, last.read_text(encoding="utf-8") + first_line + "\n")
    mutate_published(duplicate, refresh=True)
    expect_check_reject("large-duplicate-boundary", duplicate)


@test("shard size, shard count and row ceiling fail closed")
def shard_limits(tmp):
    source, _ = make_source(tmp / "one", inventory="inventory-partial.json")
    out = tmp / "one" / "out"
    run_module(BUILD_COVERAGE, "--input", source, "--output", out, "--contexts", Path(CONTEXTS),
               "--shard-rows", 4097, expect_success=False)

    many, _ = make_source(tmp / "many")
    huge_inventory = json.loads((FIXTURES / "inventory-partial.json").read_text(encoding="utf-8"))
    actions = {}
    for index in range(1, 8194):
        actions[f"00000:{index:010d}"] = {
            "section_id": 0, "section_name": "Main", "command_id": index,
            "name": f"Command {index}", "named_command": f"_RS_{index}", "context": "main",
        }
    huge_inventory["catalogs"]["actions"] = actions
    huge_inventory["inventory"]["counts"]["actions"] = len(actions)
    huge_inventory["qualification"]["counts"]["actions"] = len(actions)
    write_json(many / "inventories/partial.json", huge_inventory)
    out = tmp / "many" / "out"
    run_module(BUILD_COVERAGE, "--input", many, "--output", out, "--contexts", Path(CONTEXTS),
               "--shard-rows", 1, expect_success=False)

    # Exercise the streaming ceiling via the importable shard API; the capability
    # schema cannot otherwise express a row large enough to hit 1 MiB.
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = __import__("importlib.util").util.spec_from_file_location(
        "coverage_adversarial_builder", BUILD_COVERAGE)
    module = __import__("importlib.util").util.module_from_spec(spec)
    spec.loader.exec_module(module)
    row = {"kind": "api", "entry_key": "reaper.GetTrack", "context": "default",
           "profile_id": "a" * 64, "inventory_revision": "r", "reason": "x" * (1024 * 1024)}
    try:
        module.shard_rows([row], tmp / "row-shards")
    except module.q.QualificationError:
        pass
    else:
        raise Failure("A row above the 1 MiB ceiling was accepted")


def main():
    require_modules()
    failures = []
    for name, function in RESULTS:
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-coverage-") as directory:
            try:
                function(Path(directory))
            except Failure as error:
                print(f"FAIL {name}: {error}")
                failures.append((name, str(error)))
            except Exception:
                print(f"FAIL {name}: unexpected error")
                traceback.print_exc()
                failures.append((name, "unexpected error"))
            else:
                print(f"ok   {name}")
    if failures:
        print()
        print(f"Coverage adversarial suite found {len(failures)} failing case(s):")
        for name, detail in failures:
            print(f"  - {name}: {detail.splitlines()[0]}")
        raise SystemExit(1)
    print(f"Coverage adversarial suite passed ({len(RESULTS)} cases).")


if __name__ == "__main__":
    main()
