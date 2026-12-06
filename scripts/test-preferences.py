#!/usr/bin/env python3
"""Conformance and qualification harness for application preferences.

Offline mode loads the production ``bridge/mcp_reaper_preferences.lua``
constructor with a deterministic Lua fake native backend. It never selects a
shipped registry and never contacts REAPER. ``--qualify`` is the native-only
mode: it refuses to guess or trial a preference without reviewed, independent
evidence, keeps the shipped writable registry empty otherwise, and exits 2 for
missing native prerequisites or a blocked qualification.
"""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "bridge/mcp_reaper_preferences.lua"
FIXTURES = ROOT / "tests/fixtures/preferences"
RUNNER = FIXTURES / "offline_runner.lua"
CASE_MANIFEST = FIXTURES / "offline_cases.json"
QUALIFY_INPUT = FIXTURES / "qualify_candidates.json"
DEFAULT_REAPER = Path("/Applications/REAPER.app/Contents/MacOS/REAPER")
DEFAULT_BINARY = ROOT / "target/release" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
EXIT_BLOCKED = 2

# Required checks mirror bridge/mcp_reaper_preferences.lua::qualification_checks
# and the per-mode allOf clauses in schemas/planned/preferences/qualification.schema.json.
# A read record does not have to pass write or restart checks; those are
# not_applicable. A runtime/persist record may not borrow the read-only set.
QUALIFICATION_CHECKS = {
    "read": (
        "isolated_ini", "label_and_codec", "global_scope",
        "project_collision_absent", "baseline_read",
    ),
    "runtime": (
        "isolated_ini", "label_and_codec", "global_scope",
        "project_collision_absent", "baseline_read",
        "second_project_unchanged", "accepted_bounds", "invalid_rejected",
        "independent_effect", "postwrite_read", "restored",
    ),
    "persist": (
        "isolated_ini", "label_and_codec", "global_scope",
        "project_collision_absent", "baseline_read",
        "second_project_unchanged", "accepted_bounds", "invalid_rejected",
        "independent_effect", "postwrite_read", "restored",
        "normal_restart_read", "effective_after_restart", "restored_after_restart",
    ),
}
QUALIFICATION_CHECK_NAMES = (
    "isolated_ini", "label_and_codec", "global_scope",
    "second_project_unchanged", "project_collision_absent", "baseline_read",
    "accepted_bounds", "invalid_rejected", "independent_effect",
    "postwrite_read", "restored", "normal_restart_read",
    "effective_after_restart", "restored_after_restart",
)
QUALIFICATION_VALUES = ("pass", "fail", "blocked", "untested", "not_applicable")


def qualification_decision(mode, checks):
    """Apply the planned mode-specific eligibility rule.

    Required checks must be exactly ``pass``. A required check that is absent
    or not yet pass blocks qualification; an explicit ``fail`` fails it.
    Non-required write/restart checks may be ``not_applicable`` for a read
    record, but no recorded check may be ``fail`` or ``blocked`` in a
    qualified record. ``not_applicable`` never satisfies a required check.
    """
    required = QUALIFICATION_CHECKS.get(mode)
    if required is None:
        return "blocked", f"invalid qualification mode {mode!r}"
    if not isinstance(checks, dict):
        return "blocked", "missing qualification checks"
    for name, value in checks.items():
        if name not in QUALIFICATION_CHECK_NAMES:
            return "failed", f"unknown qualification check {name}"
        if value not in QUALIFICATION_VALUES:
            return "failed", f"invalid qualification value for {name}: {value!r}"
    for name in QUALIFICATION_CHECK_NAMES:
        if name not in checks:
            return "blocked", f"missing qualification check {name}"
    for name in required:
        value = checks.get(name)
        if value == "fail":
            return "failed", f"{name} failed"
        if value != "pass":
            return "blocked", f"{name} is not pass"
    for name, value in checks.items():
        if value == "fail":
            return "failed", f"{name} failed"
        if value == "blocked":
            return "blocked", f"{name} is blocked"
    return "qualified", "required checks pass"


def qualification_schedule_selftest():
    """Fake-record regressions; no host, backend or setter is involved."""
    read_checks = {name: "not_applicable" for name in QUALIFICATION_CHECK_NAMES}
    for name in QUALIFICATION_CHECKS["read"]:
        read_checks[name] = "pass"
    runtime_checks = {name: "not_applicable" for name in QUALIFICATION_CHECK_NAMES}
    for name in QUALIFICATION_CHECKS["runtime"]:
        runtime_checks[name] = "pass"
    persist_checks = {name: "pass" for name in QUALIFICATION_CHECKS["persist"]}
    for name in QUALIFICATION_CHECK_NAMES:
        persist_checks.setdefault(name, "not_applicable")
    missing_baseline = dict(read_checks)
    missing_baseline["baseline_read"] = "blocked"
    failed_scope = dict(read_checks)
    failed_scope["global_scope"] = "fail"
    not_applicable_required = dict(read_checks)
    not_applicable_required["isolated_ini"] = "not_applicable"
    read_as_runtime = dict(read_checks)
    missing_restart = dict(runtime_checks)
    missing_restart["normal_restart_read"] = "blocked"
    unknown_mode = dict(persist_checks)
    unknown_check = dict(read_checks)
    unknown_check["future_check"] = "pass"
    missing_recorded_check = dict(read_checks)
    missing_recorded_check.pop("restored")
    cases = [
        ("read_required_pass_with_write_restart_not_applicable",
         qualification_decision("read", read_checks), "qualified"),
        ("read_missing_required_baseline_is_blocked",
         qualification_decision("read", missing_baseline), "blocked"),
        ("read_failed_required_scope_is_failed",
         qualification_decision("read", failed_scope), "failed"),
        ("not_applicable_never_satisfies_required",
         qualification_decision("read", not_applicable_required), "blocked"),
        ("read_only_checks_do_not_qualify_runtime",
         qualification_decision("runtime", read_as_runtime), "blocked"),
        ("runtime_only_checks_do_not_qualify_persist",
         qualification_decision("persist", missing_restart), "blocked"),
        ("runtime_required_pass_with_persist_restart_inapplicable",
         qualification_decision("runtime", runtime_checks), "qualified"),
        ("persist_all_required_checks_pass",
         qualification_decision("persist", persist_checks), "qualified"),
        ("unknown_mode_is_blocked",
         qualification_decision("future_mode", unknown_mode), "blocked"),
        ("unknown_check_is_rejected",
         qualification_decision("read", unknown_check), "failed"),
        ("missing_recorded_check_is_rejected",
         qualification_decision("read", missing_recorded_check), "blocked"),
    ]
    failures = []
    for name, (actual, reason), expected in cases:
        if actual != expected:
            failures.append(f"{name}: expected {expected}, got {actual} ({reason})")
    return len(cases), failures


def _evidence_ref(name):
    path = FIXTURES / "fake_evidence" / name
    return {"path": str(path.relative_to(ROOT)), "sha256": sha256(path),
            "bytes": path.stat().st_size}


def _fake_candidate(modes=None):
    return {
        "key": "fixture.runtime", "native_name": "TEST_ONLY_bool",
        "ui_label": "Fixture boolean", "encoding": "0=false,1=true",
        "scope_evidence": [_evidence_ref("scope.json")],
        "read_evidence": [_evidence_ref("read.json")],
        "label_codec_evidence": [_evidence_ref("label_codec.json")],
        "project_collision_evidence": [_evidence_ref("project_collision.json")],
        "effect_evidence": [_evidence_ref("effect.json")],
        "operator": "fixture-operator", "date": "2026-12-05", "interest": "test",
        "profile_id": "fixture-profile", "inventory_revision": "fixture-inventory",
        "provider": "core", "provider_version": "fixture-7.86",
        "baseline": {"type": "boolean", "value": False},
        "write_value": {"type": "boolean", "value": True},
        "bounds_value": {"type": "boolean", "value": True},
        "invalid_value": {"type": "integer", "value": "1"},
        "expected_activation": "immediate",
        "independent_effect": {"lua": "return 1",
                               "before": {"type": "integer", "value": "0"},
                               "after": {"type": "integer", "value": "1"}},
        "modes": modes or ["read"],
    }


def qualification_candidate_selftest():
    """Fake reviewed candidates exercise field/evidence gating without a host or setter."""
    cases = []
    base = _fake_candidate()
    cases.append(("valid_read_candidate_has_no_problems", candidate_problems(base), False))
    missing_read = dict(base)
    missing_read["read_evidence"] = []
    cases.append(("missing_read_evidence_is_rejected", candidate_problems(missing_read), True))
    missing_baseline = dict(base)
    missing_baseline.pop("baseline")
    cases.append(("read_candidate_missing_baseline_is_rejected",
                  candidate_problems(missing_baseline), True))
    runtime_without_write = _fake_candidate(["runtime"])
    for field in ("write_value", "bounds_value", "invalid_value", "independent_effect",
                  "effect_evidence"):
        runtime_without_write.pop(field, None)
    problems = candidate_problems(runtime_without_write)
    cases.append(("runtime_candidate_missing_write_evidence_is_rejected",
                  [row for row in problems if "write_value" in row], True))
    unsupported = dict(base, modes=["future"])
    cases.append(("unsupported_mode_is_rejected", candidate_problems(unsupported), True))
    bad_ref = dict(base)
    bad_ref["read_evidence"] = [{"path": "tests/fixtures/preferences/fake_evidence/read.json",
                                 "sha256": "0" * 64, "bytes": 1}]
    bundle, evidence_problems = validate_evidence_bundle(bad_ref)
    cases.append(("bad_evidence_digest_or_size_is_rejected", evidence_problems, True))
    unrelated = dict(base)
    unrelated["read_evidence"] = [_evidence_ref("scope.json")]
    bundle, evidence_problems = validate_evidence_bundle(unrelated)
    cases.append(("unrelated_evidence_content_is_rejected", evidence_problems, True))
    empty = dict(base)
    empty["read_evidence"] = [{"path": "tests/fixtures/preferences/offline_cases.json",
                               "sha256": sha256(FIXTURES / "offline_cases.json"),
                               "bytes": (FIXTURES / "offline_cases.json").stat().st_size}]
    bundle, evidence_problems = validate_evidence_bundle(empty)
    cases.append(("unrelated_non_evidence_json_is_rejected", evidence_problems, True))
    bad_date = dict(base, date="not-a-date")
    cases.append(("invalid_candidate_date_is_rejected", candidate_problems(bad_date), True))
    bad_shape = dict(base)
    bad_shape["read_evidence"] = [{"path": "tests/fixtures/preferences/fake_evidence/read.json"}]
    cases.append(("malformed_evidence_reference_is_rejected",
                  candidate_problems(bad_shape), True))
    no_effect_before = dict(base, modes=["runtime"])
    no_effect_before["independent_effect"] = {"lua": "return 1",
                                              "after": {"type": "integer", "value": "1"}}
    cases.append(("effect_without_before_is_rejected",
                  candidate_problems(no_effect_before), True))
    no_scope = dict(base)
    no_scope["scope_evidence"] = []
    cases.append(("missing_scope_evidence_is_rejected", candidate_problems(no_scope), True))
    no_effect_evidence = dict(base, modes=["runtime"])
    no_effect_evidence["effect_evidence"] = []
    cases.append(("runtime_without_effect_evidence_is_rejected",
                  candidate_problems(no_effect_evidence), True))
    failures = []
    for name, actual, should_have_problem in cases:
        if bool(actual) != should_have_problem:
            failures.append(f"{name}: expected problems={should_have_problem}, got {actual!r}")
    return len(cases), failures


def qualification_pipeline_selftest():
    """Host-free fake launcher/backend/effect regressions for the write/restart pipeline."""
    failures = []
    total = 0

    def run(config=None, modes=None, profile_id=None, candidate_mutator=None,
            adapter_mutator=None):
        candidate = _fake_candidate(modes or ["read", "runtime", "persist"])
        if candidate_mutator:
            candidate_mutator(candidate)
        adapter = FakeAdapter(config)
        if profile_id:
            adapter.profile_id_value = profile_id
        if adapter_mutator:
            adapter_mutator(adapter)
        bundle, problems = validate_evidence_bundle(candidate)
        if problems:
            return None, problems, adapter
        return run_candidate_pipeline(adapter, candidate, bundle, "run-fixture-test"), [], adapter

    total += 1
    records, problems, adapter = run()
    if problems or not records or any(row["status"] != "qualified" for row in records):
        failures.append(f"normal_read_runtime_persist: {problems or [row['status'] for row in records]}")
    total += 1
    if any(row["status"] != "qualified" for row in records or []) or             not any(row["mode"] == "persist" for row in records or []):
        failures.append("persist_mode_record_missing_or_unqualified")

    total += 1
    def ambiguous_bounds(candidate):
        candidate["bounds_value"] = {"type": "boolean", "value": False}
    records, problems, adapter = run({"ambiguous_value": {"type": "boolean", "value": True}},
                                     modes=["runtime"], candidate_mutator=ambiguous_bounds)
    if not records or records[0]["checks"]["postwrite_read"] != "blocked":
        failures.append("ambiguous_write_is_not_blocked")
    if len([call for call in adapter.set_calls
            if call["value"] == {"type": "boolean", "value": True}]) != 1:
        failures.append("ambiguous_write_retried_or_active_value_changed")
    if adapter.set_calls and adapter.set_calls[-1]["value"] == {"type": "boolean", "value": False}:
        failures.append("ambiguous_write_auto_restored")

    total += 1
    records, problems, adapter = run({"restore_ambiguous": True}, modes=["runtime"])
    if not records or records[0]["checks"]["restored"] != "fail":
        failures.append("ambiguous_restore_is_not_failed")
    if len([call for call in adapter.set_calls
            if call["value"] == {"type": "boolean", "value": False}]) != 1:
        failures.append("ambiguous_restore_retried")

    total += 1
    records, problems, adapter = run({"effect_wrong_after": True}, modes=["runtime"])
    if not records or records[0]["checks"]["independent_effect"] != "fail":
        failures.append("wrong_effect_is_not_failed")

    total += 1
    records, problems, adapter = run({"project_mutation": True}, modes=["runtime"])
    if not records or records[0]["checks"]["second_project_unchanged"] != "fail":
        failures.append("project_mutation_is_not_failed")

    total += 1
    records, problems, adapter = run({"restart_mismatch": True}, modes=["persist"])
    if not records or records[0]["checks"]["normal_restart_read"] != "fail":
        failures.append("restart_mismatch_is_not_failed")

    total += 1
    records, problems, adapter = run({"quit_fail": True}, modes=["persist"])
    if not records or records[0]["checks"]["normal_restart_read"] != "fail":
        failures.append("quit_failure_is_not_failed")

    total += 1
    records, problems, adapter = run(profile_id="live-profile")
    if not records or all(row["status"] != "blocked" for row in records):
        failures.append("measured_profile_mismatch_is_not_blocked")

    total += 1
    candidate = _fake_candidate(["runtime"])
    for field in ("write_value", "bounds_value", "invalid_value", "independent_effect",
                  "effect_evidence"):
        candidate.pop(field, None)
    problems = candidate_problems(candidate)
    if not any("write_value" in row for row in problems):
        failures.append("runtime_without_write_evidence_is_not_rejected")

    total += 1
    records, problems, adapter = run(modes=["read"])
    if not records or len(records) != 1 or records[0]["mode"] != "read" \
            or records[0]["status"] != "qualified":
        failures.append("read_only_candidate_did_not_produce_one_qualified_record")
    elif any(records[0]["checks"][name] != "not_applicable"
             for name in ("accepted_bounds", "invalid_rejected", "independent_effect",
                          "postwrite_read", "restored", "normal_restart_read",
                          "effective_after_restart", "restored_after_restart")):
        failures.append("read_record_did_not_mark_write_checks_not_applicable")

    total += 1
    records, problems, adapter = run(modes=["persist"])
    if not records or len(records) != 1 or records[0]["mode"] != "persist" \
            or records[0]["status"] != "qualified":
        failures.append("persist_only_candidate_did_not_qualify")

    total += 1
    records, problems, adapter = run({"no_write_mutation": True}, modes=["runtime"])
    if not records or records[0]["checks"]["postwrite_read"] != "fail":
        failures.append("missing_postwrite_readback_is_not_failed")

    total += 1
    records, problems, adapter = run({"restore_rejected": True}, modes=["runtime"])
    if not records or records[0]["checks"]["restored"] != "fail":
        failures.append("rejected_restore_is_not_failed")

    total += 1
    records, problems, adapter = run({"effect_wrong_before": True}, modes=["runtime"])
    if not records or records[0]["checks"]["independent_effect"] != "fail":
        failures.append("wrong_before_effect_is_not_failed")

    total += 1
    def change_build(adapter):
        adapter.profile_data["reaper_build"] = "live-other-build"
    records, problems, adapter = run(modes=["read"], adapter_mutator=change_build)
    if not records or all(row["status"] != "blocked" for row in records):
        failures.append("measured_build_mismatch_is_not_blocked")

    def baseline_blocked(records, adapter, label):
        if not records:
            return f"{label}: no records"
        read_rows = [row for row in records if row["mode"] == "read"]
        if not read_rows or read_rows[0]["checks"]["baseline_read"] != "fail":
            return f"{label}: baseline_read was not failed"
        if any(row["status"] == "qualified" for row in records):
            return f"{label}: a mode qualified after a baseline mismatch"
        if adapter.set_calls:
            return f"{label}: setter was called before baseline proof ({len(adapter.set_calls)})"
        return None

    for label, config, mutator in (
        ("live_true_candidate_false", {"live_baseline": {"type": "boolean", "value": True}}, None),
        ("read_error", {"read_fail": True}, None),
        ("missing_live_value", {"missing_value": True}, None),
        ("typed_bool_versus_integer", {"typed_mismatch": True}, None),
        ("full_word_raw_unrelated_bits", {"raw_mismatch": True},
         lambda candidate: candidate.update({"baseline_raw_text": "0",
                                             "baseline_raw_integer": "1"})),
    ):
        total += 1
        records, problems, adapter = run(config, modes=["read", "runtime", "persist"],
                                         candidate_mutator=mutator)
        failure = baseline_blocked(records, adapter, label) if not problems else f"{label}: {problems}"
        if failure:
            failures.append(failure)
    return total, failures


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def emit(document):
    print(json.dumps(document, indent=2, sort_keys=True))


def blocked(reason, *, mode, detail=None, evidence=None):
    emit({
        "schema_version": 1,
        "mode": mode,
        "status": "blocked",
        "reason": reason,
        "detail": detail or reason,
        "recorded_at": now(),
        "checks": evidence or {},
        "writable_registry": "unchanged; requires reviewed independent evidence",
    })
    return EXIT_BLOCKED


def lua_binary():
    for candidate in (os.environ.get("LUA"), shutil.which("lua"), shutil.which("lua5.4"),
                      shutil.which("luajit")):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def run_offline():
    if not MODULE.is_file():
        return blocked(
            "production bridge/mcp_reaper_preferences.lua is absent",
            mode="offline",
            detail="Offline conformance cannot fake the production constructor. "
                   "The preferences owner must provide the constructor described in "
                   "tests/fixtures/preferences/INJECTION-API.md.",
            evidence={"production_module": {"status": "blocked", "path": str(MODULE)}},
        )
    lua = lua_binary()
    if lua is None:
        return blocked(
            "a Lua 5.4-compatible interpreter is required",
            mode="offline",
            detail="Set LUA=/path/to/lua or install lua/luajit.",
            evidence={"lua": {"status": "blocked"}},
        )
    if not RUNNER.is_file():
        return blocked("offline runner fixture is missing", mode="offline")
    try:
        manifest = json.loads(CASE_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return blocked(f"cannot read offline case manifest: {error}", mode="offline")

    command = [str(lua), str(RUNNER), str(ROOT), str(MODULE)]
    try:
        process = subprocess.run(command, text=True, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired:
        return blocked("offline conformance timed out", mode="offline")
    except OSError as error:
        return blocked(f"could not run Lua: {error}", mode="offline")

    stdout = process.stdout.strip()
    try:
        report = json.loads(stdout)
    except ValueError:
        emit({
            "schema_version": 1,
            "mode": "offline",
            "status": "failed",
            "reason": "offline runner did not return one JSON document",
            "stdout": stdout[-8000:],
            "stderr": process.stderr[-8000:],
        })
        return 1

    if process.returncode == EXIT_BLOCKED or report.get("error"):
        return blocked(report.get("error") or "production module is not constructible",
                       mode="offline",
                       detail="The production preference constructor could not be loaded.",
                       evidence={"constructor": {"status": "blocked"}})

    cases = report.get("cases", [])
    names = {case.get("name") for case in cases}
    required = list(manifest.get("required_cases", []))
    missing = [name for name in required if name not in names]
    failures = [case for case in cases if not case.get("passed")]
    minimum = int(manifest.get("minimum_cases", len(required)))

    for case in cases:
        marker = "PASS" if case.get("passed") else "FAIL"
        print(f"{marker} {case.get('name')}")
        if not case.get("passed"):
            print(f"  {case.get('error', 'no detail')}")
    print(f"\n{len(cases) - len(failures)}/{len(cases)} offline cases passed")

    if missing:
        print("Missing required offline cases:")
        for name in missing:
            print(f"  MISSING {name}")
    if len(cases) < minimum:
        print(f"Only {len(cases)} cases ran; the manifest requires at least {minimum}.")
    if report.get("native_leak"):
        print(f"The production module reached the global native stub {report['native_leak']} times.")

    schedule_total, schedule_failures = qualification_schedule_selftest()
    candidate_total, candidate_failures = qualification_candidate_selftest()
    pipeline_total, pipeline_failures = qualification_pipeline_selftest()
    unit_failures = schedule_failures + candidate_failures + pipeline_failures
    unit_total = schedule_total + candidate_total + pipeline_total
    print(f"{unit_total - len(unit_failures)}/{unit_total} qualification unit cases passed")
    for failure in unit_failures:
        print(f"  FAIL {failure}")

    if (failures or missing or len(cases) < minimum or report.get("native_leak")
            or unit_failures):
        emit({
            "schema_version": 1,
            "mode": "offline",
            "status": "failed",
            "reason": "offline conformance failures",
            "total": len(cases),
            "failed": len(failures),
            "missing_cases": missing,
            "native_leak": report.get("native_leak", 0),
            "cases": failures,
            "qualification_schedule": {
                "total": unit_total,
                "schedule": schedule_total,
                "candidate_fields": candidate_total,
                "pipeline": pipeline_total,
                "failed": len(unit_failures),
                "failures": unit_failures,
            },
        })
        return 1

    emit({
        "schema_version": 1,
        "mode": "offline",
        "status": "passed",
        "total": len(cases),
        "failed": 0,
        "fixture": "deterministic Lua fake backend",
        "production_module": str(MODULE.relative_to(ROOT)),
        "qualification_schedule": {"total": unit_total, "schedule": schedule_total,
                                   "candidate_fields": candidate_total,
                                   "pipeline": pipeline_total, "failed": 0},
    })
    return 0


def candidate_problems(candidate):
    problems = []
    modes = candidate.get("modes") or ["read"]
    if not isinstance(modes, list) or not modes:
        problems.append("modes must be a non-empty list")
        modes = ["read"]
    for mode in modes:
        if mode not in QUALIFICATION_CHECKS:
            problems.append(f"unsupported qualification mode {mode!r}")
    # Read evidence is needed for every mode; write and restart evidence is
    # deliberately not required for a read-only candidate.
    required = [
        "key", "native_name", "ui_label", "encoding", "scope_evidence",
        "read_evidence", "operator", "date", "baseline", "interest",
        "profile_id", "inventory_revision", "provider", "provider_version",
        "label_codec_evidence", "project_collision_evidence",
    ]
    if any(mode in ("runtime", "persist") for mode in modes):
        required += ["write_value", "expected_activation", "bounds_value",
                     "invalid_value", "independent_effect", "effect_evidence"]
    for field in required:
        value = candidate.get(field)
        if value in (None, "", [], {}):
            problems.append(f"missing reviewed field {field}")
    if not candidate.get("read_evidence"):
        problems.append("read_evidence is mandatory for every qualification mode")
    for field, _kind in list(EVIDENCE_FIELDS) + ([EFFECT_EVIDENCE_FIELD]
                                                  if any(mode in ("runtime", "persist")
                                                         for mode in modes) else []):
        values = candidate.get(field)
        if not isinstance(values, list) or not values:
            problems.append(f"{field} must contain reviewed evidence references")
            continue
        for ref in values:
            if not isinstance(ref, dict) or set(ref) != {"path", "sha256", "bytes"}:
                problems.append(f"{field} references must contain exactly path, sha256 and bytes")
            elif not isinstance(ref.get("bytes"), int) or ref["bytes"] < 1:
                problems.append(f"{field} reference has an invalid byte size")
            elif not isinstance(ref.get("sha256"), str) or len(ref["sha256"]) != 64:
                problems.append(f"{field} reference has an invalid digest")
    effect = candidate.get("independent_effect")
    if any(mode in ("runtime", "persist") for mode in modes):
        if not isinstance(effect, dict):
            problems.append("independent_effect must describe lua/before/after")
        else:
            for field in ("lua", "before", "after"):
                if effect.get(field) in (None, ""):
                    problems.append(f"independent_effect is missing {field}")
    date = candidate.get("date")
    if not isinstance(date, str) or _parse_timestamp(date + "T00:00:00Z" if len(date) == 10 else date) is None:
        problems.append("candidate date is not an ISO date")
    return problems


def native_prerequisites(reaper, binary):
    problems = []
    for label, path in (("REAPER", reaper), ("MCP binary", binary)):
        if path is None or not Path(path).is_file():
            problems.append(f"{label} is absent: {path}")
        elif not os.access(path, os.X_OK):
            problems.append(f"{label} is not executable: {path}")
    return problems


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def runtime_launcher():
    """Load the shared isolation launcher lazily, only on the native path."""
    spec = importlib.util.spec_from_file_location(
        "preference_runtime_launcher", ROOT / "scripts/test-runtime.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _typed_equals(left, right):
    return left == right


EVIDENCE_FIELDS = (
    ("scope_evidence", "scope"),
    ("read_evidence", "read"),
    ("label_codec_evidence", "label_codec"),
    ("project_collision_evidence", "project_collision"),
)
EFFECT_EVIDENCE_FIELD = ("effect_evidence", "independent_effect")


def _parse_timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _observation_value(observations, kind):
    for row in observations:
        if isinstance(row, dict) and row.get("kind") == kind:
            return row.get("value")
    return None


def _has_observation(observations, kind):
    return any(isinstance(row, dict) and row.get("kind") == kind for row in observations)


def _validate_evidence_content(path, ref, kind, candidate, now_value):
    problems = []
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256", "bytes"}:
        return None, ["evidence reference must contain exactly path, sha256 and bytes"]
    reference = Path(ref["path"])
    if reference.is_absolute():
        return None, [f"evidence path must be repository-relative: {ref['path']}"]
    resolved = (ROOT / reference).resolve()
    try:
        resolved.relative_to(ROOT.resolve())
    except ValueError:
        return None, [f"evidence path escapes the repository: {ref['path']}"]
    if not resolved.is_file() or resolved.is_symlink():
        return None, [f"evidence file is absent or not a regular file: {ref['path']}"]
    if not isinstance(ref.get("sha256"), str) or len(ref["sha256"]) != 64 \
            or not all(character in "0123456789abcdef" for character in ref["sha256"]):
        problems.append(f"evidence sha256 is malformed: {ref['path']}")
    if not isinstance(ref.get("bytes"), int) or ref["bytes"] < 1:
        problems.append(f"evidence byte size is malformed: {ref['path']}")
    actual_bytes = resolved.stat().st_size
    actual_digest = sha256(resolved)
    if isinstance(ref.get("bytes"), int) and ref["bytes"] != actual_bytes:
        problems.append(f"evidence byte size differs: {ref['path']} expected {ref['bytes']} got {actual_bytes}")
    if isinstance(ref.get("sha256"), str) and ref["sha256"] != actual_digest:
        problems.append(f"evidence digest differs: {ref['path']}")
    try:
        content = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return None, problems + [f"evidence is not valid JSON: {ref['path']}: {error}"]
    if not isinstance(content, dict):
        return None, problems + [f"evidence JSON must be an object: {ref['path']}"]
    required = {
        "schema_version", "kind", "key", "native_name", "provider", "provider_version",
        "profile_id", "inventory_revision", "observer", "observed_at", "run_id",
        "procedure", "observations",
    }
    missing = sorted(required - set(content))
    if missing:
        problems.append(f"evidence is missing fields {missing}: {ref['path']}")
    if content.get("schema_version") != 1:
        problems.append(f"evidence schema_version is not 1: {ref['path']}")
    if content.get("kind") != kind:
        problems.append(f"evidence kind is {content.get('kind')!r}, expected {kind!r}: {ref['path']}")
    for field in ("key", "native_name", "provider", "provider_version", "profile_id",
                  "inventory_revision"):
        if content.get(field) != candidate.get(field):
            problems.append(f"evidence {field} differs from the candidate: {ref['path']}")
    if content.get("observer") != candidate.get("operator"):
        problems.append(f"evidence observer differs from the candidate operator: {ref['path']}")
    observed_at = _parse_timestamp(content.get("observed_at"))
    if observed_at is None:
        problems.append(f"evidence observed_at is not an ISO timestamp: {ref['path']}")
    elif (observed_at - now_value).total_seconds() > 300:
        problems.append(f"evidence observed_at is in the future: {ref['path']}")
    if not isinstance(content.get("run_id"), str) or not content["run_id"]:
        problems.append(f"evidence run_id is missing: {ref['path']}")
    procedure = content.get("procedure")
    if not isinstance(procedure, dict) or not isinstance(procedure.get("name"), str) \
            or not procedure["name"].strip() or not isinstance(procedure.get("steps"), list) \
            or len(procedure["steps"]) < 2:
        problems.append(f"evidence procedure needs a name and at least two steps: {ref['path']}")
    else:
        for index, step in enumerate(procedure["steps"]):
            if not isinstance(step, dict) or not isinstance(step.get("action"), str) \
                    or not step["action"].strip() or not isinstance(step.get("observation"), str) \
                    or not step["observation"].strip():
                problems.append(f"evidence procedure step {index} is incomplete: {ref['path']}")
    observations = content.get("observations")
    if not isinstance(observations, list) or not observations:
        problems.append(f"evidence observations are empty: {ref['path']}")
        observations = []
    for index, row in enumerate(observations):
        if not isinstance(row, dict) or not isinstance(row.get("kind"), str) \
                or "value" not in row or _parse_timestamp(row.get("at")) is None:
            problems.append(f"evidence observation {index} lacks kind/value/at: {ref['path']}")
    baseline = candidate.get("baseline")
    project_values = _observation_value(observations, "project_values")
    if kind in ("scope", "project_collision"):
        if not isinstance(project_values, dict) or len(project_values) < 2 \
                or any(value != baseline for value in project_values.values()):
            problems.append(f"{kind} evidence project values do not equal the baseline: {ref['path']}")
    if kind == "scope":
        if _observation_value(observations, "scope") != "application":
            problems.append(f"scope evidence does not record application scope: {ref['path']}")
    elif kind == "read":
        if _observation_value(observations, "typed_value") != baseline:
            problems.append(f"read evidence baseline differs: {ref['path']}")
        if not _has_observation(observations, "raw_text") or not _has_observation(observations, "success"):
            problems.append(f"read evidence lacks raw_text/success: {ref['path']}")
    elif kind == "label_codec":
        if _observation_value(observations, "ui_label") != candidate.get("ui_label"):
            problems.append(f"label evidence ui_label differs: {ref['path']}")
        if _observation_value(observations, "encoding") != candidate.get("encoding"):
            problems.append(f"codec evidence encoding differs: {ref['path']}")
        if _observation_value(observations, "typed_value") != baseline:
            problems.append(f"codec evidence baseline differs: {ref['path']}")
    elif kind == "project_collision":
        if _observation_value(observations, "collision_absent") is not True:
            problems.append(f"project-collision evidence does not record absence: {ref['path']}")
        if not _has_observation(observations, "project_values"):
            problems.append(f"project-collision evidence lacks project_values: {ref['path']}")
    elif kind == "independent_effect":
        effect = candidate.get("independent_effect") or {}
        if _observation_value(observations, "before") != effect.get("before"):
            problems.append(f"effect evidence before differs: {ref['path']}")
        if _observation_value(observations, "after") != effect.get("after"):
            problems.append(f"effect evidence after differs: {ref['path']}")
    return {
        "path": path,
        "sha256": actual_digest,
        "bytes": actual_bytes,
        "kind": kind,
        "run_id": content.get("run_id"),
        "observed_at": content.get("observed_at"),
        "content": content,
    }, problems


def validate_evidence_bundle(candidate, now_value=None):
    """Validate reviewed evidence files, content, size, digest, procedure and observations."""
    now_value = now_value or datetime.now(timezone.utc)
    problems = []
    bundle = {}
    fields = list(EVIDENCE_FIELDS)
    modes = candidate.get("modes") or ["read"]
    if any(mode in ("runtime", "persist") for mode in modes):
        fields.append(EFFECT_EVIDENCE_FIELD)
    for field, kind in fields:
        refs = candidate.get(field)
        if not isinstance(refs, list) or not refs:
            problems.append(f"{field} must be a non-empty list of reviewed evidence references")
            continue
        rows = []
        for ref in refs:
            row, row_problems = _validate_evidence_content(field, ref, kind, candidate, now_value)
            problems.extend(row_problems)
            if row:
                rows.append(row)
        bundle[field] = rows
    return bundle, problems


def measured_identity(adapter, candidate):
    profile = adapter.profile()
    provider = candidate.get("provider")
    provider_row = None
    for row in profile.get("providers", []):
        if isinstance(row, dict) and (
                str(row.get("id", "")).lower() == provider
                or str(row.get("name", "")).lower() == provider):
            provider_row = row
            break
    if provider == "core":
        provider_version = profile.get("reaper_build")
    else:
        provider_version = provider_row.get("version") if provider_row else None
    return {
        "profile_id": adapter.profile_id(),
        "inventory_revision": profile.get("revision"),
        "reaper_build": profile.get("reaper_build"),
        "platform": profile.get("platform"),
        "architecture": profile.get("architecture"),
        "lua_version": profile.get("lua_version"),
        "bridge_version": profile.get("bridge_version"),
        "provider": provider,
        "provider_version": provider_version,
        "provider_available": provider_row is not None if provider != "core" else True,
        "ini_path": adapter.ini_path(),
        "ini_digest": adapter.ini_digest(),
    }


def verify_measured_identity(candidate, bundle, measured):
    problems = []
    for field in ("profile_id", "inventory_revision", "provider", "provider_version"):
        if candidate.get(field) != measured.get(field):
            problems.append(f"candidate {field} {candidate.get(field)!r} does not match the live host "
                            f"{measured.get(field)!r}")
    if measured.get("provider") == "sws" and not measured.get("provider_available"):
        problems.append("the live host does not expose the requested SWS provider")
    for business_field, rows in bundle.items():
        for row in rows:
            content = row["content"]
            for field in ("profile_id", "inventory_revision", "provider", "provider_version"):
                if content.get(field) != measured.get(field):
                    problems.append(f"{row['path']} evidence {field} {content.get(field)!r} does not "
                                    f"match the live host {measured.get(field)!r}")
    return problems


def _blank_checks():
    return {name: "not_applicable" for name in QUALIFICATION_CHECK_NAMES}


def _project_signature(rows):
    return [(row["project_id"], row.get("revision"), row.get("path")) for row in rows]


def _active_project(rows):
    return next((row["project_id"] for row in rows if row.get("active")), None)


def _value(result):
    if not isinstance(result, dict) or result.get("status") not in ("ok", "applied"):
        return None
    observation = result.get("observation") or result.get("observed")
    return observation.get("value") if isinstance(observation, dict) else None


def _result_status(result):
    return result.get("status") if isinstance(result, dict) else None


def _fresh_write(session, key, mode, value):
    current = session.read(key)
    if _result_status(current) != "ok":
        return current, current
    return session.write(key, mode, value, current["observation"]["revision"]), current


def _mode_record(mode, candidate, measured, checks, run_id, evidence_ids, evidence_runs, detail):
    status, reason = qualification_decision(mode, checks)
    binding = hashlib.sha256(json.dumps({
        "run_id": run_id, "mode": mode, "key": candidate["key"],
        "native_name": candidate["native_name"], "measured": measured,
        "evidence": sorted(set(evidence_ids)), "evidence_runs": sorted(set(evidence_runs)),
        "checks": checks,
    }, sort_keys=True).encode("utf-8")).hexdigest()
    return {
        "schema_version": 1,
        "profile_id": measured["profile_id"],
        "inventory_revision": measured["inventory_revision"],
        "key": candidate["key"],
        "native_name": candidate["native_name"],
        "provider": measured["provider"],
        "provider_version": measured["provider_version"],
        "mode": mode,
        "run_id": run_id,
        "profile_path_digest": measured["ini_digest"],
        "checks": checks,
        "evidence_ids": sorted(set(evidence_ids)) or ["0" * 64],
        "status": status,
        "detail": f"{reason}; run binding {binding}; {detail}",
    }


class FakeSession:
    def __init__(self, adapter, preserved):
        self.adapter = adapter
        self.preserved = preserved
        adapter.session_counter += 1
        self.session_id = f"fixture-session-{adapter.session_counter}"
        self.instance_id = "fixture-instance"
        self.revision_counter = 0
        self.rows = [
            {"project_id": "p1", "revision": "r1", "path": "one.rpp", "active": True},
            {"project_id": "p2", "revision": "r2", "path": "two.rpp", "active": False},
        ]
        if preserved and not adapter.config.get("restart_mismatch"):
            self.memory = dict(adapter.persisted)
        else:
            self.memory = dict(adapter.baseline)
        self.closed = False
        self.quit_called = False
        self.normal = None

    def read(self, key):
        if self.adapter.config.get("read_fail"):
            return {"status": "rejected", "error": {"code": "read_failed", "message": "fake read"}}
        value = self.memory.get(key)
        if value is None:
            return {"status": "rejected", "error": {"code": "unknown_key", "message": "fake key"}}
        observation = {
            "key": key, "revision": f"{self.session_id}-rev-{self.revision_counter}",
            "value": value, "provider": self.adapter.provider,
            "read_source": "memory", "raw_text": "0" if value.get("value") is False else "1",
            "raw_integer": None,
        }
        if self.adapter.config.get("missing_value"):
            observation.pop("value")
        if self.adapter.config.get("typed_mismatch"):
            observation["value"] = {"type": "integer", "value": "0"}
        if self.adapter.config.get("raw_mismatch"):
            observation["raw_text"] = "2"
        return {"status": "ok", "observation": observation}

    def write(self, key, mode, value, expected_revision):
        current = self.read(key)
        if current.get("status") != "ok":
            return {"status": "rejected", "dispatched": False, "error": current["error"]}
        if expected_revision != current["observation"]["revision"]:
            return {"status": "rejected", "dispatched": False,
                    "error": {"code": "stale_revision", "message": "fake stale"}}
        if value.get("type") != self.adapter.baseline[key].get("type"):
            return {"status": "rejected", "dispatched": False,
                    "error": {"code": "type_mismatch", "message": "fake type"}}
        if self.adapter.config.get("restore_rejected") and value == self.adapter.baseline[key]:
            return {"status": "rejected", "dispatched": False,
                    "error": {"code": "native_rejected", "message": "fake restore rejected"}}
        self.adapter.set_calls.append({"key": key, "mode": mode, "value": value,
                                       "expected_revision": expected_revision})
        ambiguous_value = self.adapter.config.get("ambiguous_value")
        if self.adapter.config.get("ambiguous_write") or (
                ambiguous_value is not None and value == ambiguous_value):
            return {"status": "uncertain", "key": key, "mode": mode,
                    "previous": current["observation"], "requested": value,
                    "observed": None, "host": {"provider": "core", "return_code": 0},
                    "persistence": "not_requested" if mode == "runtime" else "unknown",
                    "activation": "immediate", "effective_state": "unknown",
                    "possibly_changed": True,
                    "error": {"code": "native_rejected", "message": "fake ambiguous"}}
        if self.adapter.config.get("restore_ambiguous") and value == self.adapter.baseline[key]:
            return {"status": "uncertain", "key": key, "mode": mode,
                    "previous": current["observation"], "requested": value,
                    "observed": None, "host": {"provider": "core", "return_code": 0},
                    "persistence": "not_requested" if mode == "runtime" else "unknown",
                    "activation": "immediate", "effective_state": "unknown",
                    "possibly_changed": True,
                    "error": {"code": "ambiguous_outcome", "message": "fake restore ambiguous"}}
        if not self.adapter.config.get("no_write_mutation"):
            self.memory[key] = value
            if mode == "persist":
                self.adapter.persisted[key] = value
        self.revision_counter += 1
        if self.adapter.config.get("project_mutation"):
            self.rows[1]["revision"] = "r2-mutated"
        return {"status": "applied", "key": key, "mode": mode,
                "previous": current["observation"], "requested": value,
                "observed": {**current["observation"], "value": value,
                             "revision": f"{self.session_id}-rev-{self.revision_counter}"},
                "host": {"provider": "core", "return_code": 1},
                "persistence": "not_requested" if mode == "runtime" else "acknowledged",
                "activation": "immediate", "effective_state": "unknown",
                "possibly_changed": True}

    def effect(self, source):
        wrong = self.adapter.config.get("effect_wrong_after")
        value = self.memory.get(self.adapter.key, {"value": False})["value"]
        enabled = bool(value)
        if wrong and self.adapter.set_calls:
            enabled = False
        if self.adapter.config.get("effect_wrong_before"):
            enabled = True
        return [{"type": "integer", "value": "1" if enabled else "0"}]

    def projects(self):
        return [dict(row) for row in self.rows]

    def ensure_second_project(self):
        if len(self.rows) < 2:
            self.rows.append({"project_id": "p2", "revision": "r2", "path": "two.rpp", "active": False})
        return True

    def profile(self):
        return self.adapter.profile_data

    def ini_path(self):
        return self.adapter.profile_path

    def ini_digest(self):
        return self.adapter.profile_digest

    def quit(self):
        self.quit_called = True
        self.closed = True
        if self.adapter.config.get("quit_fail"):
            self.normal = False
            return {"exit_code": 1, "normal": False}
        self.normal = True
        return {"exit_code": 0, "normal": True}

    def close(self):
        self.closed = True


class FakeAdapter:
    """Host-free launcher/backend/effect double used by the unit regressions."""
    provider = "core"
    key = "fixture.runtime"

    def __init__(self, config=None):
        self.config = dict(config or {})
        self.profile_id_value = "fixture-profile"
        self.profile_path = "/tmp/disposable/reaper.ini"
        self.profile_digest = "a" * 64
        self.run_id = "run-fixture-qualification-1"
        self.baseline = {self.key: self.config.get(
            "live_baseline", {"type": "boolean", "value": False})}
        self.persisted = dict(self.baseline)
        self.session_counter = 0
        self.set_calls = []
        self.profile_data = {
            "revision": "fixture-inventory",
            "reaper_build": "fixture-7.86",
            "platform": "OSX64",
            "architecture": "arm64",
            "lua_version": "Lua 5.4",
            "bridge_version": "fixture",
            "providers": [{"id": "reaper", "name": "REAPER", "version": "fixture-7.86"}],
        }

    def open(self, preserve=False):
        return FakeSession(self, preserve)

    def close(self, session):
        if not session.closed:
            session.close()

    def profile(self):
        return self.profile_data

    def profile_id(self):
        return self.profile_id_value

    def ini_path(self):
        return self.profile_path

    def ini_digest(self):
        return self.profile_digest


def _same_path(left, right):
    if not left or not right:
        return False
    try:
        return Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
    except OSError:
        return False


def _read_checks(session, candidate, bundle, baseline_result, baseline_observation,
                 projects, projects_after, measured_profile):
    checks = _blank_checks()
    checks["isolated_ini"] = (
        "pass" if _same_path(session.ini_path(), measured_profile["ini_path"]) else "fail")
    checks["label_and_codec"] = "pass" if bundle.get("label_codec_evidence") else "blocked"
    checks["global_scope"] = "pass" if bundle.get("scope_evidence") else "blocked"
    stable_projects = (len(projects) >= 2 and len(projects_after) >= 2
                       and _project_signature(projects) == _project_signature(projects_after))
    checks["project_collision_absent"] = (
        "pass" if bundle.get("project_collision_evidence") and stable_projects else "fail")
    exact = _result_status(baseline_result) == "ok" and isinstance(baseline_observation, dict) \
        and "value" in baseline_observation \
        and _typed_equals(baseline_observation.get("value"), candidate.get("baseline"))
    if candidate.get("baseline_raw_text") is not None:
        exact = exact and baseline_observation.get("raw_text") == candidate["baseline_raw_text"]
    if candidate.get("baseline_raw_integer") is not None:
        exact = exact and baseline_observation.get("raw_integer") == candidate["baseline_raw_integer"]
    checks["baseline_read"] = "pass" if exact else "fail"
    checks["second_project_unchanged"] = "pass" if stable_projects else "fail"
    return checks


def _write_phase(session, candidate, mode, restore_value, effect, restore=True):
    """Return checks for one write/effect/restore phase; never retry ambiguity."""
    checks = _blank_checks()
    key = candidate["key"]
    projects_before = session.projects()
    invalid, _ = _fresh_write(session, key, mode, candidate["invalid_value"])
    if _result_status(invalid) == "rejected" and invalid.get("dispatched") is False:
        checks["invalid_rejected"] = "pass"
    else:
        checks["invalid_rejected"] = "fail"
        return checks
    bounds, _ = _fresh_write(session, key, mode, candidate["bounds_value"])
    if _result_status(bounds) == "applied" and _value(bounds) == candidate["bounds_value"]:
        checks["accepted_bounds"] = "pass"
    else:
        checks["accepted_bounds"] = "fail"
        return checks
    restored_bounds, _ = _fresh_write(session, key, mode, restore_value)
    if _result_status(restored_bounds) != "applied" or _value(restored_bounds) != restore_value:
        checks["restored"] = "fail"
        return checks

    before = session.effect(effect["lua"])
    if before != ([effect["before"]] if not isinstance(effect["before"], list) else effect["before"]):
        checks["independent_effect"] = "fail"
        return checks
    written, previous = _fresh_write(session, key, mode, candidate["write_value"])
    if _result_status(written) == "applied":
        verified = session.read(key)
        checks["postwrite_read"] = (
            "pass" if _result_status(verified) == "ok"
            and _value(verified) == candidate["write_value"] else "fail")
    else:
        checks["postwrite_read"] = "fail" if _result_status(written) == "rejected" else "blocked"
        # An uncertain dispatch must not be retried or automatically restored.
        return checks
    after = session.effect(effect["lua"])
    expected_after = effect["after"] if isinstance(effect["after"], list) else [effect["after"]]
    checks["independent_effect"] = (
        "pass" if after == expected_after else "fail")
    projects_after_write = session.projects()
    checks["second_project_unchanged"] = (
        "pass" if _project_signature(projects_before) == _project_signature(projects_after_write)
        else "fail")
    if not restore:
        return checks
    restore, _ = _fresh_write(session, key, mode, restore_value)
    if _result_status(restore) == "applied" and _value(restore) == restore_value:
        restored_read = session.read(key)
        restored_effect = session.effect(effect["lua"])
        expected_before = effect["before"] if isinstance(effect["before"], list) else [effect["before"]]
        checks["restored"] = (
            "pass" if _result_status(restored_read) == "ok"
            and _value(restored_read) == restore_value
            and restored_effect == expected_before else "fail")
    else:
        checks["restored"] = "fail"
    return checks


def _restart_checks(session, adapter, candidate, mode, restore_value, effect):
    checks = _blank_checks()
    quit_result = session.quit()
    if not quit_result.get("normal"):
        checks["normal_restart_read"] = "fail"
        return checks, None
    restarted = adapter.open(preserve=True)
    if restarted.session_id == session.session_id:
        checks["normal_restart_read"] = "fail"
        return checks, restarted
    if not _same_path(restarted.ini_path(), adapter.ini_path()) \
            or restarted.ini_digest() != adapter.ini_digest():
        checks["normal_restart_read"] = "fail"
        return checks, restarted
    persisted = restarted.read(candidate["key"])
    if _result_status(persisted) == "ok" and _value(persisted) == candidate["write_value"]:
        checks["normal_restart_read"] = "pass"
    else:
        checks["normal_restart_read"] = "fail"
        return checks, restarted
    expected_after = effect["after"] if isinstance(effect["after"], list) else [effect["after"]]
    checks["effective_after_restart"] = (
        "pass" if restarted.effect(effect["lua"]) == expected_after else "fail")
    restore, _ = _fresh_write(restarted, candidate["key"], mode, restore_value)
    if _result_status(restore) == "applied" and _value(restore) == restore_value:
        checks["restored"] = "pass"
        checks["restored_after_restart"] = "pass"
    else:
        checks["restored"] = "fail"
        checks["restored_after_restart"] = "fail"
        return checks, restarted
    second_quit = restarted.quit()
    if not second_quit.get("normal"):
        checks["restored_after_restart"] = "fail"
        return checks, None
    final = adapter.open(preserve=True)
    final_read = final.read(candidate["key"])
    expected_before = effect["before"] if isinstance(effect["before"], list) else [effect["before"]]
    if _result_status(final_read) == "ok" and _value(final_read) == restore_value \
            and final.effect(effect["lua"]) == expected_before:
        checks["restored_after_restart"] = "pass"
    else:
        checks["restored_after_restart"] = "fail"
    return checks, final


def run_candidate_pipeline(adapter, candidate, bundle, run_id):
    """Run reviewed read/runtime/persist records through one host-like adapter."""
    modes = candidate.get("modes") or ["read"]
    evidence_ids = sorted({row["sha256"] for rows in bundle.values() for row in rows})
    evidence_runs = sorted({row["run_id"] for rows in bundle.values() for row in rows
                            if row.get("run_id")})
    session = adapter.open(False)
    records = []
    try:
        measured = measured_identity(adapter, candidate)
        measured_problems = verify_measured_identity(candidate, bundle, measured)
        if measured_problems:
            for mode in modes:
                checks = _blank_checks()
                checks["isolated_ini"] = "blocked"
                records.append(_mode_record(mode, candidate, measured, checks, run_id,
                                            evidence_ids, evidence_runs,
                                            "; ".join(measured_problems)))
            return records
        session.ensure_second_project()
        projects = session.projects()
        baseline_result = session.read(candidate["key"])
        baseline_observation = (baseline_result.get("observation")
                                if _result_status(baseline_result) == "ok" else None)
        baseline = (baseline_observation.get("value")
                    if isinstance(baseline_observation, dict) else None)
        restore_value = baseline
        read_checks = _read_checks(session, candidate, bundle, baseline_result,
                                   baseline_observation, projects, session.projects(), measured)
        read_pass = all(read_checks[name] == "pass" for name in QUALIFICATION_CHECKS["read"])
        if "read" in modes:
            records.append(_mode_record("read", candidate, measured, read_checks, run_id,
                                        evidence_ids, evidence_runs,
                                        "read-only baseline and two-project observation"))
        effect = candidate.get("independent_effect") or {}
        runtime_checks = None
        if "runtime" in modes:
            if not read_pass:
                runtime_checks = _blank_checks()
                runtime_checks["baseline_read"] = "blocked"
            else:
                runtime_checks = _write_phase(session, candidate, "runtime", restore_value,
                                              effect)
                for name in QUALIFICATION_CHECKS["read"]:
                    runtime_checks[name] = read_checks[name]
            records.append(_mode_record("runtime", candidate, measured, runtime_checks, run_id,
                                        evidence_ids, evidence_runs,
                                        "guarded runtime write, effect and restore"))
        persist_checks = None
        if "persist" in modes:
            runtime_prerequisite_ok = runtime_checks is None or all(
                runtime_checks[name] == "pass" for name in QUALIFICATION_CHECKS["runtime"])
            if not read_pass or not runtime_prerequisite_ok:
                persist_checks = _blank_checks()
                persist_checks["normal_restart_read"] = "blocked"
            else:
                persist_checks = _write_phase(session, candidate, "persist", restore_value,
                                              effect, restore=False)
                for name in QUALIFICATION_CHECKS["read"]:
                    persist_checks[name] = read_checks[name]
                if all(persist_checks[name] == "pass"
                       for name in QUALIFICATION_CHECKS["runtime"]
                       if name not in ("restored", "normal_restart_read",
                                       "effective_after_restart", "restored_after_restart")):
                    restart_checks, session = _restart_checks(session, adapter, candidate,
                                                              "persist", restore_value, effect)
                    for name in ("restored", "normal_restart_read", "effective_after_restart",
                                 "restored_after_restart"):
                        persist_checks[name] = restart_checks.get(name, "blocked")
                else:
                    persist_checks["normal_restart_read"] = "blocked"
            records.append(_mode_record("persist", candidate, measured, persist_checks, run_id,
                                        evidence_ids, evidence_runs,
                                        "guarded persist write and normal restart"))
        return records
    finally:
        if session is not None:
            adapter.close(session)


class NativeSession:
    def __init__(self, adapter, stack, host, mcp, first, instance, project):
        self.adapter = adapter
        self.stack = stack
        self.host = host
        self.mcp = mcp
        self.first = first
        self.instance = instance
        self.project = project
        self.session_id = first["session_id"]
        self.instance_id = first["instance_id"]
        self.closed = False

    def _tool(self, name, arguments):
        reply = self.mcp.call("tools/call", {"name": name, "arguments": arguments})
        return reply.get("structuredContent")

    def read(self, key):
        return self._tool("get_preference", {"target": {"instance_id": self.instance_id},
                                              "key": key})

    def write(self, key, mode, value, expected_revision):
        return self._tool("set_preference", {"target": {"instance_id": self.instance_id},
                                             "key": key, "mode": mode, "value": value,
                                             "expected_revision": expected_revision})

    def effect(self, source):
        return self.adapter.runtime.execute(self.mcp, self.project, source)["values"]

    def projects(self):
        return self.adapter.runtime.projects(self.mcp, {"instance_id": self.instance_id})

    def ensure_second_project(self):
        self.adapter.runtime.execute(self.mcp, self.project,
                                     "reaper.Main_OnCommand(40859, 0); return true")
        return True

    def profile(self):
        return self._tool("get_api_qualification_profile", {})

    def ini_path(self):
        values = self.adapter.runtime.execute(self.mcp, self.project,
                                              "return reaper.get_ini_file()")["values"]
        return values[0]["value"] if values and values[0].get("type") == "string" else None

    def ini_digest(self):
        return sha256(self.host.profile)

    def quit(self):
        try:
            self.adapter.runtime.execute(self.mcp, self.project,
                                         "reaper.Main_OnCommand(40004, 0); return true")
        except Exception:
            pass
        try:
            self.host.process.wait(timeout=15)
        except Exception:
            self.stack.close()
            self.closed = True
            return {"exit_code": None, "normal": False}
        code = self.host.process.returncode
        self.stack.close()
        self.closed = True
        return {"exit_code": code, "normal": code == 0}

    def close(self):
        if not self.closed:
            self.stack.close()
            self.closed = True


class NativeAdapter:
    """Disposable real-host adapter. Qualification is invoked only through --qualify."""
    def __init__(self, reaper, binary):
        self.runtime = runtime_launcher()
        self.reaper = str(reaper)
        self.binary = str(binary)
        self.scratch = Path(tempfile.mkdtemp(prefix="mcp-reaper-pref-qualify-"))
        self.spool = self.scratch / "bridge"
        self.profile_path = None
        self.run_id = datetime.now(timezone.utc).strftime("pref-run-%Y%m%dT%H%M%SZ")
        self.profile_data = None
        self._first = None

    def open(self, preserve=False):
        stack = ExitStack()
        try:
            host = stack.enter_context(self.runtime.launch_host(
                self.reaper, self.scratch / "host", self.spool,
                preserve_profile=preserve, grace_seconds=8))
            mcp = stack.enter_context(self.runtime.client(self.binary, self.spool))
            first = self.runtime.until(lambda: self.runtime.only_instance(mcp))
            if self.profile_path is None:
                self.profile_path = host.profile
            projects = self.runtime.projects(mcp, {"instance_id": first["instance_id"]})
            if not projects:
                raise RuntimeError("the disposable host has no project")
            active = next((row for row in projects if row.get("active")), projects[0])
            project = {"instance_id": first["instance_id"],
                       "project_id": active["project_id"]}
            self._first = first
            session = NativeSession(self, stack, host, mcp, first,
                                    {"instance_id": first["instance_id"]}, project)
            if self.profile_path is None:
                self.profile_path = host.profile
            self.profile_data = session.profile()
            return session
        except Exception:
            stack.close()
            raise

    def close(self, session):
        session.close()

    def profile(self):
        return self.profile_data or {}

    def profile_id(self):
        return self.runtime.common.default_profile_id()

    def ini_path(self):
        return str(self.profile_path) if self.profile_path else None

    def ini_digest(self):
        return sha256(self.profile_path) if self.profile_path and self.profile_path.is_file() else "0" * 64


def _native_qualify(reaper, binary, candidates):
    """Run the reviewed qualification pipeline against a disposable real host."""
    adapter = NativeAdapter(reaper, binary)
    try:
        records = []
        for candidate in candidates:
            bundle, evidence_problems = validate_evidence_bundle(candidate)
            if evidence_problems:
                records.append({
                    "schema_version": 1, "mode": "read", "status": "blocked",
                    "reason": "reviewed evidence content is invalid",
                    "detail": "; ".join(evidence_problems),
                    "key": candidate.get("key"),
                })
                continue
            records.extend(run_candidate_pipeline(adapter, candidate, bundle, adapter.run_id))
        return records
    finally:
        shutil.rmtree(adapter.scratch, ignore_errors=True)


def run_qualify(reaper, binary):
    configured_reaper = os.environ.get("REAPER_EXE") or os.environ.get("REAPER")
    reaper = Path(reaper) if reaper else (Path(configured_reaper)
                                          if configured_reaper else DEFAULT_REAPER)
    binary = Path(binary) if binary else (Path(os.environ["MCP_REAPER_BINARY"])
                                          if os.environ.get("MCP_REAPER_BINARY") else DEFAULT_BINARY)
    prereq = native_prerequisites(reaper, binary)
    if prereq:
        return blocked(
            "native qualification prerequisites are missing",
            mode="qualify",
            detail="; ".join(prereq),
            evidence={
                "reaper": {"status": "blocked" if not Path(reaper).is_file() else "present",
                            "path": str(reaper)},
                "binary": {"status": "blocked" if not Path(binary).is_file() else "present",
                            "path": str(binary)},
                "disposable_profile": {"status": "blocked"},
                "persistence": {"status": "blocked"},
            },
        )

    if not QUALIFY_INPUT.is_file():
        return blocked(
            "no reviewed native candidate list",
            mode="qualify",
            detail="tests/fixtures/preferences/qualify_candidates.json is absent. "
                   "No preference may be trial-written without reviewed label, scope, "
                   "codec and independent observation evidence.",
            evidence={
                "reaper": {"status": "present", "path": str(reaper)},
                "binary": {"status": "present", "path": str(binary)},
                "disposable_profile": {"status": "untested"},
                "scope": {"status": "blocked"},
                "independent_effect": {"status": "blocked"},
                "persistence": {"status": "blocked"},
            },
        )

    try:
        document = json.loads(QUALIFY_INPUT.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return blocked(f"cannot read native candidate list: {error}", mode="qualify")
    candidates = document.get("candidates", [])
    if not candidates:
        return blocked(
            "no reviewed native candidate is available",
            mode="qualify",
            detail="The candidate list is empty, so the shipped writable registry stays empty. "
                   "A candidate needs an independently observed Preferences label or documented "
                   "global semantics, exact codec, scope and collision evidence, and a separate "
                   "effective-value observation before the first setter call.",
            evidence={
                "reaper": {"status": "present", "path": str(reaper)},
                "binary": {"status": "present", "path": str(binary)},
                "launcher": {"status": "available", "module": "scripts/test-runtime.py",
                              "entry": "launch_host", "preserve_profile": True},
                "host_run": {"status": "not_started",
                              "reason": "no reviewed candidate evidence"},
                "candidate_list": {"status": "blocked",
                                    "path": str(QUALIFY_INPUT.relative_to(ROOT))},
                "disposable_profile": {"status": "not_started"},
                "scope": {"status": "blocked"},
                "independent_effect": {"status": "blocked"},
                "persistence": {"status": "blocked"},
            },
        )

    # A candidate is test input, never a grant of eligibility. Every candidate
    # must already carry reviewed evidence; a missing field blocks the whole run
    # before a disposable host or a setter is touched.
    problems = {}
    for index, candidate in enumerate(candidates):
        found = candidate_problems(candidate)
        if found:
            problems[str(index)] = found
    if problems:
        return blocked(
            "candidate evidence is incomplete",
            mode="qualify",
            detail="No host was launched and no setter was called.",
            evidence={"candidate_problems": problems,
                      "disposable_profile": {"status": "not_started"},
                      "scope": {"status": "blocked"},
                      "independent_effect": {"status": "blocked"},
                      "persistence": {"status": "blocked"}},
        )

    try:
        records = _native_qualify(reaper, binary, candidates)
    except Exception as error:
        return blocked(
            "native qualification host did not start or complete",
            mode="qualify",
            detail=str(error),
            evidence={"host_run": {"status": "blocked"},
                      "disposable_profile": {"status": "blocked"},
                      "scope": {"status": "blocked"},
                      "independent_effect": {"status": "blocked"},
                      "persistence": {"status": "blocked"}},
        )
    statuses = {row.get("status") for row in records}
    overall = ("qualified" if records and statuses == {"qualified"}
               else "blocked" if "blocked" in statuses or not records else "failed")
    emit({"schema_version": 1, "mode": "qualify", "status": overall,
          "records": records, "writable_registry": "unchanged by this test CLI"})
    return 0 if overall == "qualified" else (EXIT_BLOCKED if overall == "blocked" else 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true",
                        help="run deterministic fake-backend conformance (the default)")
    parser.add_argument("--qualify", action="store_true",
                        help="run native disposable-profile qualification (exit 2 when blocked)")
    parser.add_argument("--reaper", help="REAPER executable for --qualify")
    parser.add_argument("--binary", help="mcp-reaper executable for --qualify")
    args = parser.parse_args()
    if args.offline and args.qualify:
        parser.error("choose --offline or --qualify")
    if args.offline:
        return run_offline()
    if args.qualify:
        return run_qualify(args.reaper, args.binary)
    # No native arguments: offline is the deterministic default.
    return run_offline()


if __name__ == "__main__":
    sys.exit(main())
