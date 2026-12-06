#!/usr/bin/env python3
"""Offline completeness tests for the native tool-coverage gate (G1).

These tests never launch REAPER.  They build synthetic JSONL route logs to
prove the gate:

* requires every published tool, including ``renew_artifact``;
* accepts only the declared empty-registry typed-negative contract for
  ``get_preference`` and ``set_preference`` after ``list_preferences`` proves
  the registry is empty;
* rejects synthetic records unless explicitly allowed for offline tests;
* keeps route/contract exercise separate from qualified preference evidence.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TOOL_COVERAGE = ROOT / "scripts" / "tool-coverage.py"
PREFERENCE_SURFACE = ROOT / "scripts" / "test-preference-surface.py"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # Python 3.14 dataclasses resolve their defining module through
    # sys.modules, so an unregistered spec would fail at class creation.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


coverage = load_module("tool_coverage_gate", TOOL_COVERAGE)
surface_spec = importlib.util.spec_from_file_location(
    "preference_surface", PREFERENCE_SURFACE
)
surface = importlib.util.module_from_spec(surface_spec)
sys.modules["preference_surface"] = surface
surface_spec.loader.exec_module(surface)

CASES = []


def case(function):
    CASES.append(function)
    return function


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def success_records(expected):
    records = []
    for name in sorted(expected):
        if name in {"get_preference", "set_preference"}:
            continue
        if name == "list_preferences":
            records.append({
                "tool": "list_preferences",
                "outcome": "ok",
                "status": "ok",
                "route": coverage.EMPTY_REGISTRY_ROUTE,
                "total": 0,
                "entries": [],
                "next_offset": None,
            })
        else:
            records.append({"tool": name})
    return records


def zero_records(*, synthetic=False, get_code="unknown_key",
                 set_dispatched=False, get_route=None, set_route=None):
    return [
        {
            "tool": "get_preference",
            "outcome": "rejected",
            "route": get_route or coverage.EMPTY_REGISTRY_ROUTE,
            "error": {"code": get_code},
            "synthetic": synthetic,
        },
        {
            "tool": "set_preference",
            "outcome": "rejected",
            "route": set_route or coverage.EMPTY_REGISTRY_ROUTE,
            "error": {"code": "unknown_key"},
            "dispatched": set_dispatched,
            "synthetic": synthetic,
        },
    ]


def complete_records(expected):
    return success_records(expected) + zero_records()


def write_jsonl(path, records):
    path.write_text(
        "\n".join(json.dumps(record, sort_keys=True) for record in records) + "\n",
        encoding="utf-8",
    )


def run_cli(*arguments):
    return subprocess.run(
        [sys.executable, str(TOOL_COVERAGE), *map(str, arguments)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def compiled_server_names():
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    candidates = []
    if os.environ.get("MCP_REAPER_BINARY"):
        candidates.append(Path(os.environ["MCP_REAPER_BINARY"]))
    target_dir = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    if not target_dir.is_absolute():
        target_dir = ROOT / target_dir
    candidates.extend((target_dir / "release" / executable, target_dir / "debug" / executable))
    binary = next((path for path in candidates if path.is_file()), None)
    require(binary is not None,
            "a compiled mcp-reaper binary is required for tools/list denominator parity")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "tool-coverage", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-tool-list-") as temporary:
        result = subprocess.run(
            [str(binary), "--bridge-dir", temporary],
            input="".join(json.dumps(message) + "\n" for message in messages),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=30, check=False,
        )
    require(result.returncode == 0, result.stderr)
    replies = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    listed = next((reply for reply in replies if reply.get("id") == 2), None)
    require(isinstance(listed, dict) and isinstance(listed.get("result"), dict),
            f"compiled tools/list produced no result: {result.stdout!r} {result.stderr!r}")
    tools = listed["result"].get("tools")
    require(isinstance(tools, list), "compiled tools/list result has no tools list")
    names = [tool.get("name") for tool in tools if isinstance(tool, dict)]
    require(len(names) == len(tools) and all(isinstance(name, str) for name in names),
            "compiled tools/list contains a malformed descriptor")
    return names


@case
def complete_native_sequence_is_satisfiable():
    expected = coverage.published_tools()
    evaluation = coverage.evaluate_records(complete_records(expected), expected=expected)
    require(not evaluation.missing, f"complete sequence missing {evaluation.missing}")
    require(evaluation.covered_count == evaluation.total, evaluation)
    require(evaluation.zero_covered == {"get_preference", "set_preference"}, evaluation.zero_covered)
    require("renew_artifact" in evaluation.successful, "renew_artifact must be a successful route")
    require(evaluation.empty_registry, "empty list proof was not recognised")


@case
def renew_artifact_is_not_silently_excluded():
    expected = coverage.published_tools()
    records = [record for record in complete_records(expected)
               if record.get("tool") != "renew_artifact"]
    evaluation = coverage.evaluate_records(records, expected=expected)
    require(evaluation.missing == ["renew_artifact"], evaluation.missing)


@case
def every_other_published_tool_remains_required():
    expected = coverage.published_tools()
    for name in ("start_artifact_export", "open_artifact", "read_artifact",
                 "release_artifact", "list_preferences", "start_render",
                 "get_project_name", "inspect_tracks", "create_midi_item",
                 "create_midi_notes"):
        records = [record for record in complete_records(expected)
                   if record.get("tool") != name]
        evaluation = coverage.evaluate_records(records, expected=expected)
        require(name in evaluation.missing, f"{name} was silently excluded: {evaluation.missing}")


@case
def empty_registry_requires_explicit_list_proof():
    expected = coverage.published_tools()
    records = [record for record in complete_records(expected)
               if record.get("tool") != "list_preferences"]
    records.append({"tool": "list_preferences"})
    evaluation = coverage.evaluate_records(records, expected=expected)
    require(not evaluation.empty_registry, "plain list success proved an empty registry")
    require("get_preference" in evaluation.missing, evaluation.missing)
    require("set_preference" in evaluation.missing, evaluation.missing)

    records = [record for record in complete_records(expected)
               if record.get("tool") != "list_preferences"]
    records.append({"tool": "list_preferences", "outcome": "ok", "total": 0})
    evaluation = coverage.evaluate_records(records, expected=expected)
    require(not evaluation.empty_registry, "total=0 without an empty entries list proved zero eligibility")
    require("get_preference" in evaluation.missing, evaluation.missing)


@case
def non_empty_registry_disables_zero_eligibility():
    expected = coverage.published_tools()
    records = [record for record in complete_records(expected)
               if record.get("tool") != "list_preferences"]
    records.append({
        "tool": "list_preferences",
        "outcome": "ok",
        "route": coverage.EMPTY_REGISTRY_ROUTE,
        "total": 1,
        "entries": [{"key": "fixture.key"}],
        "next_offset": None,
    })
    evaluation = coverage.evaluate_records(records, expected=expected)
    require(not evaluation.empty_registry, "non-empty list proved an empty registry")
    require("get_preference" in evaluation.missing, evaluation.missing)
    require("set_preference" in evaluation.missing, evaluation.missing)


@case
def typed_negative_code_and_route_must_match():
    expected = coverage.published_tools()
    wrong_code = success_records(expected) + zero_records(get_code="profile_mismatch")
    evaluation = coverage.evaluate_records(wrong_code, expected=expected)
    require("get_preference" in evaluation.missing, evaluation.missing)

    wrong_route = success_records(expected) + zero_records(get_route="preference.other")
    evaluation = coverage.evaluate_records(wrong_route, expected=expected)
    require("get_preference" in evaluation.missing, evaluation.missing)


@case
def setter_must_declare_no_dispatch():
    expected = coverage.published_tools()
    records = success_records(expected) + zero_records(set_dispatched=True)
    evaluation = coverage.evaluate_records(records, expected=expected)
    require("set_preference" in evaluation.missing, evaluation.missing)


@case
def malformed_records_fail_closed():
    expected = coverage.published_tools()
    records = complete_records(expected) + [{"tool": 7}, {"outcome": "ok"}]
    evaluation = coverage.evaluate_records(records, expected=expected)
    require(len(evaluation.route_errors) == 2, evaluation.route_errors)


@case
def synthetic_records_are_ignored_by_default():
    expected = coverage.published_tools()
    records = success_records(expected)
    records.append({
        "tool": "list_preferences", "outcome": "ok", "route": coverage.EMPTY_REGISTRY_ROUTE,
        "total": 0, "entries": [], "synthetic": True,
    })
    records.extend(zero_records(synthetic=True))
    evaluation = coverage.evaluate_records(records, expected=expected)
    require({"get_preference", "set_preference"} <= set(evaluation.missing), evaluation.missing)

    allowed = coverage.evaluate_records(records, expected=expected, allow_synthetic=True)
    require(not allowed.missing, f"synthetic self-test records did not pass when allowed: {allowed.missing}")


@case
def cli_reports_success_and_missing_renew():
    expected = coverage.published_tools()
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-tool-coverage-") as temporary:
        complete = Path(temporary) / "complete.jsonl"
        write_jsonl(complete, complete_records(expected))
        result = run_cli(complete)
        require(result.returncode == 0, result.stderr)
        require("typed zero-eligibility" in result.stdout, result.stdout)
        require("get_preference" in result.stdout, result.stdout)

        missing = Path(temporary) / "missing-renew.jsonl"
        write_jsonl(missing, [record for record in complete_records(expected)
                              if record.get("tool") != "renew_artifact"])
        result = run_cli(missing)
        require(result.returncode == 1, result.stdout + result.stderr)
        require("renew_artifact" in result.stderr, result.stderr)


@case
def cli_requires_allow_synthetic_for_synthetic_only_routes():
    expected = coverage.published_tools()
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-tool-coverage-") as temporary:
        path = Path(temporary) / "synthetic.jsonl"
        records = success_records(expected)
        records.append({
            "tool": "list_preferences", "outcome": "ok", "route": coverage.EMPTY_REGISTRY_ROUTE,
            "total": 0, "entries": [], "synthetic": True,
        })
        records.extend(zero_records(synthetic=True))
        write_jsonl(path, records)
        rejected = run_cli(path)
        require(rejected.returncode == 1, rejected.stdout + rejected.stderr)
        require("get_preference" in rejected.stderr, rejected.stderr)
        allowed = run_cli("--allow-synthetic", path)
        require(allowed.returncode == 0, allowed.stdout + allowed.stderr)


@case
def preference_surface_synthetic_log_integrates_with_gate():
    expected = coverage.published_tools()
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-tool-coverage-") as temporary:
        surface_log = Path(temporary) / "surface.jsonl"
        result = subprocess.run(
            [sys.executable, str(PREFERENCE_SURFACE), "--synthetic", "--coverage", str(surface_log)],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        require(result.returncode == 0, result.stdout + result.stderr)
        productions = json.loads(surface_log.read_text(encoding="utf-8").splitlines()[0])
        require(productions["synthetic"] is True, productions)

        base = success_records(expected)
        base.append({"tool": "list_preferences"})
        combined = Path(temporary) / "combined.jsonl"
        write_jsonl(combined, base + [json.loads(line) for line in
                                      surface_log.read_text(encoding="utf-8").splitlines()])
        rejected = run_cli(combined)
        require(rejected.returncode == 1, rejected.stdout + rejected.stderr)
        allowed = run_cli("--allow-synthetic", combined)
        require(allowed.returncode == 0, allowed.stdout + allowed.stderr)


@case
def preference_surface_self_test_and_synthetic_pass():
    for arguments in (["--self-test"], ["--synthetic"]):
        result = subprocess.run(
            [sys.executable, str(PREFERENCE_SURFACE), *arguments],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        require(result.returncode == 0, f"{arguments}: {result.stdout}{result.stderr}")


@case
def native_sequence_runs_preference_surface_before_gate():
    text = (ROOT / "scripts/test-native.sh").read_text(encoding="utf-8")
    require("preference-surface" in text, "test-native.sh does not run the preference surface suite")
    require(text.index("preference-surface") < text.index("tool-coverage.py"),
            "tool-coverage runs before the preference surface route producer")
    require('python3 scripts/tool-coverage.py "$coverage"' in text,
            "test-native.sh does not gate the same coverage log")


@case
def declared_zero_eligibility_is_narrow_and_auditable():
    require(set(coverage.ZERO_ELIGIBILITY) == {"get_preference", "set_preference"},
            coverage.ZERO_ELIGIBILITY)
    for name, rule in coverage.ZERO_ELIGIBILITY.items():
        require(rule["route"] == coverage.EMPTY_REGISTRY_ROUTE, (name, rule))
        require(rule["error_code"] == "unknown_key", (name, rule))
        require(rule.get("reason"), (name, rule))
    require(coverage.ZERO_ELIGIBILITY["set_preference"]["require_dispatched_false"] is True,
            coverage.ZERO_ELIGIBILITY)


@case
def compiled_tools_list_matches_the_checked_in_denominator():
    expected = coverage.published_tools()
    names = compiled_server_names()
    require(len(names) == len(set(names)), "compiled tools/list contains duplicate names")
    require(set(names) == expected,
            "compiled tools/list differs from checked-in schemas: "
            f"server-only={sorted(set(names) - expected)} file-only={sorted(expected - set(names))}")
    for name in ("get_project_name", "inspect_tracks", "create_midi_item", "create_midi_notes"):
        require(name in expected, f"legacy descriptor {name} is absent from the denominator")


@case
def successful_unknown_or_malformed_legacy_output_earns_no_coverage():
    common = load_module("reaper_common_output_contract", ROOT / "scripts/test-reaper.py")
    for name, payload in (
        ("get_project_name", {}),
        ("inspect_tracks", {"tracks": {}}),
        ("create_midi_item", {}),
        ("create_midi_notes", {"item_guid": "{bad}", "inserted_count": 0}),
    ):
        try:
            common.validate_tool_payload(name, {"structuredContent": payload})
        except AssertionError:
            pass
        else:
            raise AssertionError(f"malformed successful payload for {name} passed its output contract")
    try:
        common.validate_tool_payload("not_a_published_tool", {"structuredContent": {}})
    except AssertionError:
        pass
    else:
        raise AssertionError("a successful unknown tool payload silently earned coverage")
    common.validate_tool_payload("get_project_name", {"structuredContent": {"name": "fixture.rpp"}})


def main():
    passed = []
    failed = []
    for function in CASES:
        try:
            function()
        except Exception as error:  # noqa: BLE001 - report every completeness failure
            failed.append((function.__name__, error))
            print(f"FAIL {function.__name__}: {error}")
        else:
            passed.append(function.__name__)
            print(f"PASS {function.__name__}")
    print(f"\n{len(passed)}/{len(CASES)} tool-coverage gate cases passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
