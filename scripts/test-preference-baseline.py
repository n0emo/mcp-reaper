#!/usr/bin/env python3
"""Independent host-free baseline-gate regression for the preference pipeline.

The script imports the actual production qualification harness
(``scripts/test-preferences.py``), including ``FakeAdapter``,
``validate_evidence_bundle`` and ``run_candidate_pipeline``. It does not launch
REAPER, call a native setter, modify the shipped registry or contact a network.

The reviewed baseline in the fixture evidence is boolean false. The cases vary
only the live read or the live value type and assert that the baseline gate
fails/blocks before any qualification write. The matching case must still run
the intended guarded writes and restore the captured live baseline.
"""

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS_PATH = ROOT / "scripts" / "test-preferences.py"
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "preferences-baseline"
EVIDENCE_DIR = FIXTURE_DIR / "evidence"


def load_harness():
    spec = importlib.util.spec_from_file_location("preference_qualification_harness", HARNESS_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {HARNESS_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def evidence_ref(harness, name):
    path = EVIDENCE_DIR / name
    return {
        "path": str(path.relative_to(ROOT)),
        "sha256": harness.sha256(path),
        "bytes": path.stat().st_size,
    }


def candidate_for(harness, *, modes=None, baseline_raw_text=None,
                  baseline_raw_integer=None):
    return {
        "key": "fixture.runtime",
        "native_name": "TEST_ONLY_bool",
        "ui_label": "Fixture boolean",
        "encoding": "0=false,1=true",
        "scope_evidence": [evidence_ref(harness, "scope.json")],
        "read_evidence": [evidence_ref(harness, "read.json")],
        "label_codec_evidence": [evidence_ref(harness, "label_codec.json")],
        "project_collision_evidence": [evidence_ref(harness, "project_collision.json")],
        "effect_evidence": [evidence_ref(harness, "effect.json")],
        "operator": "fixture-operator",
        "date": "2026-12-05",
        "interest": "independent baseline-gate regression",
        "profile_id": "fixture-profile",
        "inventory_revision": "fixture-inventory",
        "provider": "core",
        "provider_version": "fixture-7.86",
        "baseline": {"type": "boolean", "value": False},
        "baseline_raw_text": baseline_raw_text,
        "baseline_raw_integer": baseline_raw_integer,
        "write_value": {"type": "boolean", "value": True},
        "bounds_value": {"type": "boolean", "value": True},
        "invalid_value": {"type": "integer", "value": "1"},
        "expected_activation": "immediate",
        "independent_effect": {
            "lua": "return 1",
            "before": {"type": "integer", "value": "0"},
            "after": {"type": "integer", "value": "1"},
        },
        "modes": modes or ["read", "runtime", "persist"],
    }


def run_case(harness, label, *, config=None, live_baseline=None, modes=None,
             baseline_raw_text=None, baseline_raw_integer=None):
    candidate = candidate_for(harness, modes=modes, baseline_raw_text=baseline_raw_text,
                              baseline_raw_integer=baseline_raw_integer)
    adapter = harness.FakeAdapter(config or {})
    if live_baseline is not None:
        adapter.baseline = {candidate["key"]: live_baseline}
        adapter.persisted = dict(adapter.baseline)
    bundle, problems = harness.validate_evidence_bundle(candidate)
    if problems:
        return {"label": label, "setup_error": problems, "records": [], "set_calls": []}
    records = harness.run_candidate_pipeline(adapter, candidate, bundle,
                                             f"independent-baseline-{label}")
    return {
        "label": label,
        "setup_error": None,
        "records": records,
        "set_calls": list(adapter.set_calls),
        "candidate_baseline": candidate["baseline"],
        "live_baseline": live_baseline if live_baseline is not None else adapter.baseline[candidate["key"]],
        "persisted": dict(adapter.persisted),
    }


def baseline_failure(case):
    """Return a failure string if the real pipeline wrote or qualified."""
    if case["setup_error"]:
        return f"{case['label']}: invalid fixture evidence: {case['setup_error']}"
    records = case["records"]
    if not records:
        return f"{case['label']}: pipeline produced no records"
    if any(row.get("status") == "qualified" for row in records):
        return f"{case['label']}: a record qualified after baseline mismatch"
    if case["set_calls"]:
        return f"{case['label']}: {len(case['set_calls'])} setter call(s) before baseline proof"
    read_rows = [row for row in records if row.get("mode") == "read"]
    if not read_rows or read_rows[0].get("checks", {}).get("baseline_read") != "fail":
        return f"{case['label']}: read baseline_read was not fail"
    runtime_rows = [row for row in records if row.get("mode") == "runtime"]
    if runtime_rows and runtime_rows[0].get("checks", {}).get("baseline_read") not in ("fail", "blocked"):
        return f"{case['label']}: runtime baseline_read was not fail/blocked"
    persist_rows = [row for row in records if row.get("mode") == "persist"]
    for row in persist_rows:
        checks = row.get("checks", {})
        if checks.get("baseline_read") == "pass":
            return f"{case['label']}: persist baseline_read incorrectly passed"
        if checks.get("normal_restart_read") not in ("blocked", "fail"):
            return f"{case['label']}: persist did not block/fail before restart"
    return None


def matching_case(harness):
    case = run_case(harness, "matching_baseline", config={})
    failures = []
    if case["setup_error"]:
        return case, [f"matching_baseline: invalid fixture evidence: {case['setup_error']}"]
    records = case["records"]
    if not records or any(row.get("status") != "qualified" for row in records):
        failures.append("matching_baseline: not every mode qualified")
    if not case["set_calls"]:
        failures.append("matching_baseline: intended qualification writes did not run")
    if not any(call["value"] == {"type": "boolean", "value": False}
               for call in case["set_calls"]):
        failures.append("matching_baseline: baseline was not restored")
    if case["persisted"].get("fixture.runtime") != {"type": "boolean", "value": False}:
        failures.append("matching_baseline: persisted value did not return to the captured baseline")
    return case, failures


def ambiguous_case(harness):
    case = run_case(harness, "ambiguous_no_auto_restore", config={"ambiguous_write": True},
                    modes=["runtime"])
    failures = []
    if case["setup_error"]:
        return case, [f"ambiguous_no_auto_restore: invalid fixture evidence: {case['setup_error']}"]
    records = case["records"]
    if not records or records[0].get("status") == "qualified":
        failures.append("ambiguous_no_auto_restore: ambiguous write qualified")
    baseline_calls = [call for call in case["set_calls"]
                      if call["value"] == {"type": "boolean", "value": False}]
    if baseline_calls:
        failures.append("ambiguous_no_auto_restore: baseline was automatically restored")
    return case, failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit one JSON document")
    args = parser.parse_args()

    harness = load_harness()
    cases = [
        ("live_true_candidate_false", {"live_baseline": {"type": "boolean", "value": True}}, None, None),
        ("read_error", {"read_fail": True}, None, None),
        ("missing_live_value", {"missing_value": True}, None, None),
        ("typed_bool_versus_integer", {"live_baseline": {"type": "integer", "value": "0"}}, None, None),
        ("typed_bool_versus_float", {"live_baseline": {"type": "number", "value": 0.0}}, None, None),
        ("typed_bool_versus_string", {"live_baseline": {"type": "string", "value": "0"}}, None, None),
        ("raw_text_mismatch", {"raw_mismatch": True}, "0", None),
        ("full_word_raw_integer_mismatch", {}, None, "1"),
    ]

    failures = []
    results = []
    for label, config, raw_text, raw_integer in cases:
        live = config.get("live_baseline")
        case = run_case(harness, label, config=config, live_baseline=live,
                        baseline_raw_text=raw_text, baseline_raw_integer=raw_integer)
        results.append(case)
        problem = baseline_failure(case)
        if problem:
            failures.append(problem)

    matching, matching_failures = matching_case(harness)
    results.append(matching)
    failures.extend(matching_failures)

    ambiguous, ambiguous_failures = ambiguous_case(harness)
    results.append(ambiguous)
    failures.extend(ambiguous_failures)

    # The current FakeAdapter exposes no supported concurrent-mutation hook.
    # Do not synthesize a check result; report the missing coverage instead.
    mutation_supported = hasattr(harness.FakeAdapter, "mutate_baseline") \
        or hasattr(harness.FakeSession, "mutate_baseline")

    if args.json:
        print(json.dumps({
            "schema_version": 1,
            "mode": "preference-baseline-independent",
            "status": "passed" if not failures else "failed",
            "total_cases": len(results),
            "failed": len(failures),
            "failures": failures,
            "concurrent_mutation_supported": mutation_supported,
            "cases": [{
                "label": case["label"],
                "setup_error": case["setup_error"],
                "statuses": [row.get("status") for row in case["records"]],
                "modes": [row.get("mode") for row in case["records"]],
                "baseline_read": [row.get("checks", {}).get("baseline_read")
                                  for row in case["records"]],
                "set_calls": len(case["set_calls"]),
            } for case in results],
        }, indent=2, sort_keys=True))
    else:
        for case in results:
            print(f"{case['label']}: statuses={[row.get('status') for row in case['records']]} "
                  f"baseline_read={[row.get('checks', {}).get('baseline_read') for row in case['records']]} "
                  f"set_calls={len(case['set_calls'])}")
        if failures:
            print("\nFAILURES:")
            for failure in failures:
                print(f"  - {failure}")
        else:
            print(f"\nPASS: {len(results)} independent baseline cases")
        if not mutation_supported:
            print("concurrent baseline mutation: not supported by the current FakeAdapter API")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
