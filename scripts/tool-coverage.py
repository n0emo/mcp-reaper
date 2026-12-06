#!/usr/bin/env python3
"""Check published tool coverage from native routes or a coverage bundle.

The native log contains one JSON object per line.  A successful route is the
historical ``{"tool": "get_project_name"}`` shape (or an explicit successful
``outcome``).  A preference tool may instead satisfy an explicitly declared
typed-negative contract.  That exception is deliberately narrow:

* ``list_preferences`` must succeed and prove ``total == 0`` with no entries.
* ``get_preference`` and ``set_preference`` may then log ``rejected`` with
  ``route == "preference.empty_registry"`` and ``error.code == "unknown_key"``.
* ``set_preference`` must also report ``dispatched == false``.

The shipped writable registry is empty, so this is route/contract exercise, not
qualified preference evidence.  If the list is not proven empty, or any other
published tool (including ``renew_artifact``) lacks a successful route, the
gate fails honestly.  Synthetic records are never accepted unless the caller
explicitly opts in for offline self-tests.

Examples::

    python3 scripts/tool-coverage.py native-calls.jsonl
    python3 scripts/tool-coverage.py --bundle dist/coverage
    python3 scripts/tool-coverage.py --bundle dist/coverage --routes native-calls.jsonl
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Iterable

root = Path(__file__).resolve().parents[1]

SUCCESS_OUTCOMES = {"ok", "success", "applied", "unchanged"}
NEGATIVE_OUTCOMES = {"rejected", "negative", "error", "failed", "refused"}
EMPTY_REGISTRY_ROUTE = "preference.empty_registry"

# Explicit, auditable declaration of the only typed-negative coverage route.
# A tool listed here is still required to be declared by a published schema and
# still requires a matching typed record; nothing is silently excluded.
ZERO_ELIGIBILITY: dict[str, dict[str, Any]] = {
    "get_preference": {
        "route": EMPTY_REGISTRY_ROUTE,
        "error_code": "unknown_key",
        "reason": "The shipped writable registry is empty; no key is qualified for this profile.",
    },
    "set_preference": {
        "route": EMPTY_REGISTRY_ROUTE,
        "error_code": "unknown_key",
        "require_dispatched_false": True,
        "reason": "The shipped writable registry is empty; a set cannot reach a native setter.",
    },
}


@dataclasses.dataclass
class RouteEvaluation:
    expected: set[str]
    successful: set[str]
    zero_covered: set[str]
    missing: list[str]
    empty_registry: bool
    synthetic_tools: set[str]
    route_errors: list[str]

    @property
    def covered(self) -> set[str]:
        return self.successful | self.zero_covered

    @property
    def covered_count(self) -> int:
        return len(self.covered)

    @property
    def total(self) -> int:
        return len(self.expected)


def published_tools(repository: Path = root) -> set[str]:
    expected: set[str] = set()
    for schema in sorted((repository / "schemas").glob("*-tools.json")):
        value = json.loads(schema.read_text(encoding="utf-8"))
        expected.update(tool["name"] for tool in value if isinstance(tool, dict) and "name" in tool)
    return expected


def _tool(record: Any) -> str | None:
    if not isinstance(record, dict):
        return None
    name = record.get("tool")
    return name if isinstance(name, str) and name else None


def _outcome(record: dict[str, Any]) -> str:
    value = record.get("outcome", record.get("result", "ok"))
    return str(value).lower() if value is not None else "ok"


def _synthetic(record: dict[str, Any]) -> bool:
    return record.get("synthetic") is True


def _error_code(record: dict[str, Any]) -> str | None:
    error = record.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        return error["code"]
    value = record.get("error_code")
    return value if isinstance(value, str) else None


def _empty_registry_proof(records: Iterable[dict[str, Any]], allow_synthetic: bool) -> bool:
    for record in records:
        if _tool(record) != "list_preferences":
            continue
        if _outcome(record) not in SUCCESS_OUTCOMES:
            continue
        if _synthetic(record) and not allow_synthetic:
            continue
        total = record.get("total")
        entries = record.get("entries")
        if total == 0 and entries == []:
            return True
    return False


def evaluate_records(
    records: Iterable[dict[str, Any]],
    *,
    expected: set[str] | None = None,
    allow_synthetic: bool = False,
) -> RouteEvaluation:
    """Evaluate native route records against the published tool set."""
    expected = published_tools() if expected is None else set(expected)
    materialized = [record for record in records if record is not None]
    successful: set[str] = set()
    negative: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    synthetic_tools: set[str] = set()
    route_errors: list[str] = []

    for index, record in enumerate(materialized, 1):
        name = _tool(record)
        if name is None:
            route_errors.append(f"line {index}: record has no string tool name")
            continue
        if _synthetic(record) and not allow_synthetic:
            synthetic_tools.add(name)
            continue
        outcome = _outcome(record)
        if outcome in SUCCESS_OUTCOMES:
            successful.add(name)
        elif outcome in NEGATIVE_OUTCOMES:
            negative[name].append(record)
        else:
            route_errors.append(f"line {index}: unknown outcome {outcome!r} for {name}")

    empty_registry = _empty_registry_proof(materialized, allow_synthetic)
    zero_covered: set[str] = set()
    if empty_registry:
        for name, rule in ZERO_ELIGIBILITY.items():
            if name not in expected or name in successful:
                continue
            matches = []
            for record in negative.get(name, []):
                if record.get("route") != rule["route"]:
                    continue
                if _error_code(record) != rule["error_code"]:
                    continue
                if rule.get("require_dispatched_false") and record.get("dispatched") is not False:
                    continue
                matches.append(record)
            if matches:
                zero_covered.add(name)

    missing = sorted(expected - successful - zero_covered)
    return RouteEvaluation(
        expected=expected,
        successful=successful,
        zero_covered=zero_covered,
        missing=missing,
        empty_registry=empty_registry,
        synthetic_tools=synthetic_tools,
        route_errors=route_errors,
    )


def _read_jsonl(path: Path | str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"{path}:{number}: expected one JSON object per line")
        records.append(value)
    return records


def evaluate_tool_log(
    path: Path | str,
    *,
    expected: set[str] | None = None,
    allow_synthetic: bool = False,
) -> RouteEvaluation:
    return evaluate_records(
        _read_jsonl(path), expected=expected, allow_synthetic=allow_synthetic
    )


def check_tool_log(
    path: Path,
    expected: set[str] | None = None,
    *,
    allow_synthetic: bool = False,
) -> tuple[int, int, list[str]]:
    """Backward-compatible tuple: covered, total, missing."""
    evaluation = evaluate_tool_log(
        path, expected=expected, allow_synthetic=allow_synthetic
    )
    return evaluation.covered_count, evaluation.total, evaluation.missing


def _coverage_module():
    spec = importlib.util.spec_from_file_location(
        "build_coverage", root / "scripts" / "build-coverage.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tool_status_from_bundle(
    bundle: Path | str,
    *,
    target: str | None = None,
    profile_sha256: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return tool identity -> aggregate capability status for a bundle."""

    bc = _coverage_module()
    manifest, profiles = bc.load_bundle_rows(bundle, target=target, profile_sha256=profile_sha256)
    targets_by_profile = {
        summary["profile"]["path"]: target_name
        for target_name, target_summary in manifest["targets"].items()
        for summary in target_summary["profiles"]
    }
    priority = {status: rank for rank, status in enumerate(
        ("passed", "unsupported", "untested", "reopened", "blocked", "failed"))}
    result: dict[str, dict[str, Any]] = {}
    for summary, rows in profiles:
        reference = summary["profile"]
        for row in rows:
            if row["kind"] != "tool":
                continue
            item = result.setdefault(row["entry_key"],
                                     {"contexts": {}, "passed": True, "routes": set(), "profiles": {}})
            cell = item["profiles"].setdefault(reference["sha256"],
                                               {"target": targets_by_profile[reference["path"]], "contexts": {}})
            context, status = row["context"], row["status"]
            cell["contexts"][context] = status
            if priority[status] >= priority[item["contexts"].get(context, "passed")]:
                item["contexts"][context] = status
            item["routes"].add(row["route"])
            item["passed"] &= status == "passed"
    for item in result.values():
        item["routes"] = sorted(item["routes"])
    return result


def check_bundle(
    bundle: Path | str,
    *,
    target: str | None = None,
    profile_sha256: str | None = None,
    routes: Path | str | None = None,
    allow_synthetic: bool = False,
) -> tuple[int, int, list[str]]:
    expected = published_tools()
    statuses = tool_status_from_bundle(bundle, target=target, profile_sha256=profile_sha256)
    successful = {name for name, item in statuses.items() if item["passed"]}
    zero_covered: set[str] = set()
    if routes is not None and target is None and profile_sha256 is None:
        evaluation = evaluate_tool_log(
            routes, expected=expected, allow_synthetic=allow_synthetic
        )
        zero_covered = evaluation.zero_covered
    missing = sorted(expected - successful - zero_covered)
    incomplete = sorted(
        name for name, item in statuses.items()
        if not item["passed"] and name not in zero_covered
    )
    covered = len(expected) - len(missing)
    return covered, len(expected), sorted(set(missing) | set(incomplete))


def _print_evaluation(evaluation: RouteEvaluation, prefix: str) -> None:
    print(
        f"{prefix}: {evaluation.covered_count}/{evaluation.total} tools "
        f"({len(evaluation.successful)} successful routes, "
        f"{len(evaluation.zero_covered)} typed zero-eligibility contracts)."
    )
    if evaluation.zero_covered:
        names = ", ".join(sorted(evaluation.zero_covered))
        print(
            f"Intentional zero eligibility: {names}; {EMPTY_REGISTRY_ROUTE} "
            "(shipped writable registry empty, unknown_key, no setter dispatched)."
        )
    if evaluation.synthetic_tools:
        print(
            "Synthetic records were ignored for native coverage: "
            + ", ".join(sorted(evaluation.synthetic_tools)),
            file=sys.stderr,
        )
    for error in evaluation.route_errors:
        print("Invalid coverage record: " + error, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("calls", nargs="?", type=Path,
                        help="JSONL log containing native route records")
    parser.add_argument("--bundle", type=Path,
                        help="Read capability rows from a generated coverage bundle")
    parser.add_argument("--target", help="Restrict bundle checks to one native target")
    parser.add_argument("--profile-sha256", help="Restrict bundle checks to one profile file digest")
    parser.add_argument("--routes", type=Path,
                        help="Route/contract log paired with an unfiltered coverage bundle")
    parser.add_argument("--allow-synthetic", action="store_true",
                        help="Allow synthetic records for offline self-tests only")
    parser.add_argument("--json", action="store_true", help="Emit a machine-readable result")
    args = parser.parse_args(argv)

    if args.bundle is not None:
        if args.calls is not None:
            parser.error("use either a tool-call log or --bundle, not both")
        if args.routes is not None and (args.target is not None or args.profile_sha256 is not None):
            parser.error("--routes has no per-profile attribution and requires an unfiltered bundle")
        try:
            covered, total, missing = check_bundle(
                args.bundle, target=args.target, profile_sha256=args.profile_sha256,
                routes=args.routes, allow_synthetic=args.allow_synthetic,
            )
        except (OSError, ValueError) as error:
            print(f"tool-coverage: {error}", file=sys.stderr)
            return 1
        result = {
            "mode": "bundle", "covered": covered, "total": total, "missing": missing,
        }
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(f"Native MCP tool coverage: {covered}/{total} tools passed in the coverage bundle.")
        if missing:
            print("Missing or incomplete tool rows: " + ", ".join(missing), file=sys.stderr)
            return 1
        return 0

    if args.calls is None:
        parser.error("supply a route JSONL log or --bundle")
    try:
        evaluation = evaluate_tool_log(
            args.calls, allow_synthetic=args.allow_synthetic
        )
    except (OSError, ValueError) as error:
        print(f"tool-coverage: {error}", file=sys.stderr)
        return 1
    result = {
        "mode": "routes",
        "covered": evaluation.covered_count,
        "total": evaluation.total,
        "missing": evaluation.missing,
        "successful": sorted(evaluation.successful),
        "zero_eligible": sorted(evaluation.zero_covered),
        "empty_registry": evaluation.empty_registry,
        "synthetic_ignored": sorted(evaluation.synthetic_tools),
        "route_errors": evaluation.route_errors,
    }
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        _print_evaluation(evaluation, "Native MCP tool coverage")
    if evaluation.missing:
        print(
            "Missing successful routes or declared typed contracts: "
            + ", ".join(evaluation.missing),
            file=sys.stderr,
        )
        return 1
    if evaluation.route_errors:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
