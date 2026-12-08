#!/usr/bin/env python3
"""Host-free MCP-01 client-record projection and exit-code tests.

Imports ``scripts/test-mcp-clients.py`` only. No SDK, REAPER, server process or
network access is required. Fake runner results prove that actual observations
are projected without inventing passing cancellation/negotiation evidence.

Exit codes: 0 pass, 1 a check failed, 2 the harness module is missing.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "scripts/test-mcp-clients.py"
TESTS = []


class SkipTest(Exception):
    """A host-free SDK transport check is unavailable in this interpreter."""


def test(fn):
    TESTS.append(fn)
    return fn


def load_harness():
    spec = importlib.util.spec_from_file_location("mcp_reaper_test_mcp_clients", HARNESS)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {HARNESS}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_result(*, client="python-mcp-sdk", version="1.30.0", cancellation=None,
                unsupported_version=None, negotiated_after_unsupported="2025-11-25",
                extension_search=None, job_cancellation=None):
    checks = {
        "initialize": {"ok": True, "detail": "initialized 2025-11-25"},
        "structured_result": {"ok": True, "detail": "get_project_name returned structuredContent"},
        "tool_error": {"ok": True, "detail": "invalid arguments returned isError plus text"},
        "unknown_tool": {"ok": True, "detail": "unknown tool produced code -32602"},
        "unknown_cancellation": {
            "ok": True,
            "detail": (
                "unknown id 987654321: 1 notification(s), ping ok; "
                "duplicate id 987654321: 2 notification(s), ping ok; "
                "completed id 1: 1 notification(s), ping ok"
            ),
            "observation": {
                "observer": "python-sdk-read-stream",
                "reply_observed": False,
                "observed_responses": 3,
                "unmatched_responses": 0,
                "probe_windows": 3,
                "responses_complete": True,
                "reply_ids": [],
                "unmatched_ids": [],
                "quiescence": {
                    "barrier_id": 7,
                    "prior_ids": [5, 6],
                    "pending_prior_ids": [],
                    "late_prior_ids": [],
                    "barrier_elapsed_ms": 119,
                    "barrier_pending": False,
                    "error": None,
                    "complete": True,
                },
            },
        },
        "unsupported_version": unsupported_version
        if unsupported_version is not None
        else {"ok": True, "detail": "unsupported request negotiated 2025-11-25"},
        "negotiated_after_unsupported": negotiated_after_unsupported,
        "in_flight_cancellation": cancellation
        if cancellation is not None
        else {"ok": True, "detail": "notifications/cancelled observed and ping progressed"},
        "cooperative_job_cancellation": job_cancellation
        if job_cancellation is not None
        else {"ok": True, "detail": "terminal cooperative job state was 'cancelled'"},
        "disconnect_recovery": {"ok": True, "detail": "fresh stdio session initialized"},
        "extension_search": extension_search,
    }
    return {
        "schema_version": 1,
        "client": client,
        "client_version": version,
        "implementation": "fixture implementation",
        "requested_protocol": "2025-11-25",
        "negotiated_protocol": "2025-11-25",
        "runtime": "fixture runtime",
        "server_info": {"name": "mcp-reaper", "version": "fixture"},
        "tools": ["get_project_name", "search_extensions", "start_lua_job"],
        "checks": checks,
        "transcript": [{"kind": "fixture"}],
    }


class Case:
    def __init__(self, harness, root):
        self.h = harness
        self.root = Path(root)
        self.args = SimpleNamespace(expected_extension=["ReaImGui"])
        self.counter = 0

    def transcript(self, label="client"):
        self.counter += 1
        path = self.root / f"{label}-{self.counter}.transcript.json"
        path.write_text(json.dumps({"client": label, "events": []}) + "\n", encoding="utf-8")
        return path

    def record(self, result, *, stock=True, synthetic=False, profile_kind=None,
               expected=None, profile_id=None):
        kind = "synthetic" if synthetic else (
            profile_kind or ("stock" if stock else "extensions")
        )
        identifier = profile_id or f"fixture-{kind}-{self.counter + 1}"
        path = self.transcript(identifier)
        return self.h.record_for(
            result,
            self.args,
            identifier,
            path,
            stock,
            self.root,
            synthetic=synthetic,
            profile_kind=kind,
            expected=expected,
        )

    def native_quad(self, *, cancellation=None, unsupported_version=None,
                    stock_entries=None, extension_entries=None, expected=None):
        expected = self.args.expected_extension if expected is None else expected
        if stock_entries is None:
            stock_entries = [{"id": "reaimgui", "name": "ReaImGui", "installed": False, "available": False}]
        if extension_entries is None:
            extension_entries = [{"id": "reaimgui", "name": "ReaImGui", "installed": True, "available": True}]
        records = []
        for client, version in (("python-mcp-sdk", "1.30.0"), ("typescript-mcp-sdk", "1.32.2")):
            stock = fake_result(
                client=client,
                version=version,
                cancellation=cancellation,
                unsupported_version=unsupported_version,
                extension_search={"entries": stock_entries, "total": len(stock_entries)},
            )
            extension = fake_result(
                client=client,
                version=version,
                cancellation=cancellation,
                unsupported_version=unsupported_version,
                extension_search={"entries": extension_entries, "total": len(extension_entries)},
            )
            records.append(self.record(stock, stock=True, profile_kind="stock", expected=expected))
            records.append(self.record(extension, stock=False, profile_kind="extensions", expected=expected))
        return records


def check(record, name, outcome):
    value = record["checks"].get(name)
    assert value is not None, f"{name} was dropped from the record"
    assert value.get("outcome") == outcome, (name, value)
    return value


@test
def cancellation_true_projects_passed(case):
    record = case.record(fake_result())
    value = check(record, "in_flight_cancellation", "passed")
    assert "transcript" in value, value


@test
def cancellation_unsupported_projects_unsupported(case):
    record = case.record(
        fake_result(cancellation={
            "ok": False,
            "detail": "notifications/cancelled was sent; ping did not progress "
                      "(request cancellation unsupported by this server)",
        })
    )
    value = check(record, "in_flight_cancellation", "unsupported")
    assert "transcript" not in value, value


@test
def cancellation_unexplained_false_projects_failed(case):
    record = case.record(
        fake_result(cancellation={"ok": False, "detail": "transport closed unexpectedly"})
    )
    value = check(record, "in_flight_cancellation", "failed")
    assert "transcript" in value, value


@test
def unknown_tool_failure_is_retained(case):
    result = fake_result()
    result["checks"]["unknown_tool"] = {
        "ok": False,
        "detail": "unknown tool produced code None",
    }
    record = case.record(result)
    value = check(record, "unknown_tool", "failed")
    assert "transcript" in value, value
    assert case.h.record_exit_code([record], synthetic=False) == 1


@test
def unknown_tool_missing_is_blocked(case):
    result = fake_result()
    del result["checks"]["unknown_tool"]
    record = case.record(result)
    check(record, "unknown_tool", "blocked")


@test
def unknown_cancellation_detail_is_explicit(case):
    record = case.record(fake_result())
    value = check(record, "unknown_cancellation", "passed")
    for label in ("unknown id", "duplicate id", "completed id"):
        assert label in value["detail"], value
    assert value["observation"]["reply_observed"] is False, value
    assert value["observation"]["unmatched_responses"] == 0, value


@test
def unknown_cancellation_failure_is_retained(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"] = {
        "ok": False,
        "detail": "completed id 1: ping timed out",
        "observation": {
            "observer": "python-sdk-read-stream",
            "reply_observed": False,
            "observed_responses": 2,
            "unmatched_responses": 0,
            "probe_windows": 3,
            "responses_complete": False,
            "reply_ids": [],
            "unmatched_ids": [],
            "quiescence": {
                "barrier_id": 7,
                "prior_ids": [5, 6],
                "pending_prior_ids": [],
                "late_prior_ids": [],
                "barrier_elapsed_ms": 119,
                "barrier_pending": False,
                "error": None,
                "complete": True,
            },
        },
    }
    record = case.record(result)
    value = check(record, "unknown_cancellation", "failed")
    assert "completed id 1" in value["detail"], value
    assert case.h.record_exit_code([record], synthetic=False) == 1


@test
def unknown_cancellation_missing_proof_is_blocked(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"] = {
        "ok": True,
        "detail": "unknown/completed/duplicate cancellation probes completed",
    }
    record = case.record(result)
    check(record, "unknown_cancellation", "blocked")


@test
def unknown_cancellation_reply_forces_failed(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"] = {
        "ok": True,
        "detail": "synthetic pass claim",
        "observation": {
            "observer": "typescript-sdk-transport",
            "reply_observed": True,
            "observed_responses": 4,
            "unmatched_responses": 0,
            "probe_windows": 3,
            "responses_complete": True,
            "reply_ids": [987654321],
            "unmatched_ids": [],
            "quiescence": {
                "barrier_id": 7,
                "prior_ids": [5, 6],
                "pending_prior_ids": [],
                "late_prior_ids": [],
                "barrier_elapsed_ms": 119,
                "barrier_pending": False,
                "error": None,
                "complete": True,
            },
        },
    }
    record = case.record(result)
    value = check(record, "unknown_cancellation", "failed")
    assert "987654321" in value["detail"], value
    assert record["checks"]["unknown_cancellation"]["observation"]["reply_observed"] is True
    assert case.h.record_exit_code([record], synthetic=False) == 1


@test
def unknown_cancellation_unmatched_forces_failed(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"] = {
        "ok": True,
        "detail": "synthetic pass claim",
        "observation": {
            "observer": "python-sdk-read-stream",
            "reply_observed": False,
            "observed_responses": 4,
            "unmatched_responses": 1,
            "probe_windows": 3,
            "responses_complete": True,
            "reply_ids": [],
            "unmatched_ids": [4242],
            "quiescence": {
                "barrier_id": 7,
                "prior_ids": [5, 6],
                "pending_prior_ids": [],
                "late_prior_ids": [],
                "barrier_elapsed_ms": 119,
                "barrier_pending": False,
                "error": None,
                "complete": True,
            },
        },
    }
    record = case.record(result)
    value = check(record, "unknown_cancellation", "failed")
    assert "4242" in value["detail"], value
    assert case.h.record_exit_code([record], synthetic=False) == 1


@test
def unknown_cancellation_insufficient_proof_is_blocked(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"]["observation"] = {
        "observer": "python-sdk-read-stream",
        "reply_observed": False,
        "observed_responses": 1,
        "unmatched_responses": 0,
        "probe_windows": 3,
        "responses_complete": False,
        "reply_ids": [],
        "unmatched_ids": [],
        "quiescence": {
            "barrier_id": 7,
            "prior_ids": [5, 6],
            "pending_prior_ids": [],
            "late_prior_ids": [],
            "barrier_elapsed_ms": 119,
            "barrier_pending": False,
            "error": None,
            "complete": True,
        },
    }
    record = case.record(result)
    check(record, "unknown_cancellation", "blocked")


@test
def quiescence_missing_blocks(case):
    result = fake_result()
    del result["checks"]["unknown_cancellation"]["observation"]["quiescence"]
    record = case.record(result)
    check(record, "unknown_cancellation", "blocked")


@test
def quiescence_incomplete_blocks_even_with_ok_true(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"]["observation"]["quiescence"] = {
        "barrier_id": 7,
        "prior_ids": [5, 6],
        "pending_prior_ids": [5, 6],
        "late_prior_ids": [],
        "barrier_elapsed_ms": 119,
        "barrier_pending": False,
        "error": None,
        "complete": False,
    }
    record = case.record(result)
    check(record, "unknown_cancellation", "blocked")
    assert case.h.record_exit_code([record], synthetic=False) == 2


@test
def quiescence_late_prior_blocks(case):
    result = fake_result()
    result["checks"]["unknown_cancellation"]["observation"]["quiescence"] = {
        "barrier_id": 7,
        "prior_ids": [5, 6],
        "pending_prior_ids": [],
        "late_prior_ids": [5],
        "barrier_elapsed_ms": 119,
        "barrier_pending": False,
        "error": None,
        "complete": False,
    }
    record = case.record(result)
    check(record, "unknown_cancellation", "blocked")


@test
def unknown_cancellation_missing_is_blocked(case):
    result = fake_result()
    del result["checks"]["unknown_cancellation"]
    record = case.record(result)
    check(record, "unknown_cancellation", "blocked")


@test
def quiescence_incomplete_blocks_native_qualification(case):
    records = case.native_quad()
    records[0]["checks"]["unknown_cancellation"]["observation"]["quiescence"] = {
        "barrier_id": 7,
        "prior_ids": [5, 6],
        "pending_prior_ids": [5, 6],
        "late_prior_ids": [],
        "barrier_elapsed_ms": 119,
        "barrier_pending": False,
        "error": None,
        "complete": False,
    }
    assert case.h.record_exit_code(records, synthetic=False) == 2
    assert case.h.run_qualified(records, synthetic=False) is False


@test
def unknown_check_missing_blocks_native_exit(case):
    for name in ("unknown_tool", "unknown_cancellation"):
        records = case.native_quad()
        records[0]["checks"][name] = {
            "outcome": "blocked",
            "detail": f"{name} was not observed",
        }
        assert case.h.record_exit_code(records, synthetic=False) == 2, name
        assert case.h.run_qualified(records, synthetic=False) is False, name


@test
def synthetic_missing_unknown_check_exits_2(case):
    records = synthetic_pair(case, drop="unknown_cancellation")
    for record in records:
        check(record, "unknown_cancellation", "blocked")
    assert case.h.record_exit_code(records, synthetic=True) == 2


@test
def unsupported_version_failure_is_retained(case):
    record = case.record(
        fake_result(unsupported_version={
            "ok": False,
            "detail": "unsupported-version negotiation failed",
        }, negotiated_after_unsupported=None)
    )
    value = check(record, "unsupported_version", "failed")
    assert "transcript" in value, value
    assert record["negotiated_after_unsupported"] is None, record
    assert case.h.record_exit_code([record], synthetic=False) == 1  # observed failure wins


@test
def unsupported_version_missing_is_blocked(case):
    result = fake_result()
    del result["checks"]["unsupported_version"]
    record = case.record(result)
    check(record, "unsupported_version", "blocked")


@test
def unsupported_version_pass_without_negotiation_is_blocked(case):
    record = case.record(
        fake_result(
            unsupported_version={"ok": True, "detail": "unsupported request negotiated 2025-11-25"},
            negotiated_after_unsupported=None,
        )
    )
    check(record, "unsupported_version", "blocked")


@test
def initialize_pass_without_negotiated_protocol_is_blocked(case):
    result = fake_result()
    result["negotiated_protocol"] = None
    record = case.record(result)
    check(record, "initialize", "blocked")


@test
def missing_required_check_is_blocked_and_native_exits_2(case):
    records = case.native_quad()
    result = fake_result(extension_search={"entries": [], "total": 0})
    del result["checks"]["disconnect_recovery"]
    records[0] = case.record(result, stock=True, profile_kind="stock")
    assert case.h.record_exit_code(records, synthetic=False) == 2
    assert case.h.run_qualified(records, synthetic=False) is False


@test
def empty_expected_extension_is_not_vacuous_absence(case):
    records = case.native_quad(expected=[])
    assert check(records[0], "extension_absence", "blocked")["outcome"] == "blocked"
    assert check(records[1], "extension_presence", "blocked")["outcome"] == "blocked"
    assert case.h.record_exit_code(records, synthetic=False) == 2
    assert case.h.run_qualified(records, synthetic=False) is False


@test
def extension_presence_requires_every_expected_name(case):
    case.args.expected_extension = ["ReaImGui", "SWS"]
    records = case.native_quad(
        extension_entries=[
            {"id": "reaimgui", "name": "ReaImGui", "installed": True, "available": False},
            {"id": "sws", "name": "SWS Extension", "installed": False, "available": False},
        ],
        expected=["ReaImGui", "SWS"],
    )
    value = check(records[1], "extension_presence", "failed")
    assert "sws" in value["detail"].lower(), value
    assert case.h.record_exit_code(records, synthetic=False) == 1


@test
def extension_availability_is_evidence_even_without_install_detection(case):
    available = {"id": "sws", "name": "SWS Extension", "installed": False, "available": True}
    records = case.native_quad(stock_entries=[available], extension_entries=[available],
                               expected=["SWS Extension"])
    for stock, extension in zip(records[::2], records[1::2]):
        check(stock, "extension_absence", "failed")
        check(extension, "extension_presence", "passed")


@test
def incomplete_extension_inventory_cannot_prove_absence(case):
    for inventory in ({"entries": [], "total": 1},
                      {"entries": [{"id": "sws", "name": "SWS Extension"}], "total": 1}):
        check(case.record(fake_result(extension_search=inventory), expected=["sws"]),
              "extension_absence", "blocked")


@test
def full_native_pass_exits_0_and_qualifies(case):
    records = case.native_quad()
    assert case.h.record_exit_code(records, synthetic=False) == 0
    assert case.h.run_qualified(records, synthetic=False) is True
    for record in records:
        assert record["qualification"] is False  # set by the caller after run_qualified
        assert record["profile_kind"] in {"stock", "extensions"}
        assert set(case.h.REQUIRED_CHECKS) <= set(record["checks"])


@test
def unsupported_cancellation_exits_0_but_does_not_qualify(case):
    cancellation = {
        "ok": False,
        "detail": "ping did not progress (request cancellation unsupported by this server)",
    }
    records = case.native_quad(cancellation=cancellation)
    assert case.h.record_exit_code(records, synthetic=False) == 0
    assert case.h.run_qualified(records, synthetic=False) is False


@test
def native_requires_both_stock_and_extension_profiles(case):
    stock_only = [
        case.record(fake_result(client=client), stock=True, profile_kind="stock")
        for client in ("python-mcp-sdk", "typescript-mcp-sdk")
    ]
    assert case.h.record_exit_code(stock_only, synthetic=False) == 2
    assert case.h.run_qualified(stock_only, synthetic=False) is False


@test
def both_independent_clients_are_required(case):
    records = case.native_quad()
    python_only = [record for record in records if record["client"] == "python-mcp-sdk"]
    assert case.h.record_exit_code(python_only, synthetic=False) == 2
    assert case.h.run_qualified(python_only, synthetic=False) is False


@test
def failed_takes_precedence_over_blocked(case):
    records = case.native_quad()
    records[0]["checks"]["tool_error"] = {
        "outcome": "failed",
        "detail": "invalid arguments raised instead of a tool result",
        "transcript": records[0]["checks"]["tool_error"]["transcript"],
    }
    records[1]["checks"]["disconnect_recovery"] = {
        "outcome": "blocked",
        "detail": "fixture blocked",
    }
    assert case.h.record_exit_code(records, synthetic=False) == 1


def synthetic_pair(case, *, drop=None):
    records = []
    for client, version in (("python-mcp-sdk", "1.30.0"), ("typescript-mcp-sdk", "1.32.2")):
        result = fake_result(
            client=client,
            version=version,
            cancellation={
                "ok": False,
                "detail": "ping did not progress (request cancellation unsupported by this server)",
            },
            job_cancellation={"ok": False, "detail": "not requested"},
        )
        if drop:
            del result["checks"][drop]
        records.append(
            case.record(result, synthetic=True, profile_kind="synthetic", expected=[])
        )
    return records


@test
def synthetic_partial_report_is_not_qualification(case):
    records = synthetic_pair(case)
    for record in records:
        assert record["profile_kind"] == "synthetic", record
        assert record["qualification"] is False, record
        check(record, "extension_presence", "blocked")
        check(record, "extension_absence", "blocked")
        check(record, "cooperative_job_cancellation", "blocked")
    assert case.h.record_exit_code(records, synthetic=True) == 0
    assert case.h.run_qualified(records, synthetic=True) is False


@test
def synthetic_missing_protocol_core_exits_2(case):
    records = synthetic_pair(case, drop="initialize")
    for record in records:
        check(record, "initialize", "blocked")
    assert case.h.record_exit_code(records, synthetic=True) == 2


@test
def no_records_is_never_a_pass(case):
    assert case.h.record_exit_code([], synthetic=True) == 2
    assert case.h.record_exit_code([], synthetic=False) == 2


@test
def actual_sdk_observer_transports(case):
    try:
        import mcp  # noqa: F401
    except Exception as error:
        raise SkipTest(f"pinned Python MCP SDK is not importable: {error}") from error
    node = shutil.which("node")
    typescript_sdk = (
        ROOT
        / "tests/fixtures/mcp-clients/typescript/node_modules/@modelcontextprotocol/sdk/package.json"
    )
    if node is None or not typescript_sdk.is_file():
        raise SkipTest("TypeScript SDK/Node is not available")
    python_selftest = ROOT / "tests/fixtures/mcp-clients/python/observer_selftest.py"
    typescript_selftest = ROOT / "tests/fixtures/mcp-clients/typescript/observer-selftest.mjs"
    python_result = subprocess.run(
        [sys.executable, str(python_selftest)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert python_result.returncode == 0, python_result.stderr + python_result.stdout
    typescript_result = subprocess.run(
        [node, str(typescript_selftest)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=typescript_selftest.parent,
    )
    assert typescript_result.returncode == 0, typescript_result.stderr + typescript_result.stdout


@test
def record_has_schema_identity_fields(case):
    record = case.record(fake_result())
    assert record["schema_version"] == 1
    assert record["profile_kind"] == "stock"
    assert record["qualification"] is False
    assert record["negotiated_after_unsupported"] == "2025-11-25"
    assert record["transport"] == "stdio"
    for name in case.h.REQUIRED_CHECKS:
        assert name in record["checks"], name


def main():
    if not HARNESS.is_file():
        print(f"BLOCKED: missing {HARNESS}", file=sys.stderr)
        return 2
    try:
        harness = load_harness()
    except Exception as error:
        print(f"BLOCKED: cannot import harness: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    results = []
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-client-records-") as temporary:
        for function in TESTS:
            case = Case(harness, Path(temporary) / function.__name__)
            case.root.mkdir(parents=True, exist_ok=True)
            try:
                function(case)
            except SkipTest as error:
                results.append((function.__name__, "SKIP", str(error)))
            except Exception as error:
                results.append((function.__name__, "FAIL", f"{type(error).__name__}: {error}\n{traceback.format_exc()}"))
            else:
                results.append((function.__name__, "PASS", ""))
    for name, status, detail in results:
        if status == "PASS":
            print(f"PASS {name}")
        elif status == "SKIP":
            print(f"SKIP {name}: {detail}")
        else:
            print(f"FAIL {name}: {detail}")
    failures = sum(1 for _name, status, _detail in results if status == "FAIL")
    skips = sum(1 for _name, status, _detail in results if status == "SKIP")
    print(f"\n{len(results) - failures - skips} passed, {failures} failed, {skips} skipped")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
