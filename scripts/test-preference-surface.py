#!/usr/bin/env python3
"""Exercise the empty shipped preference registry surface and typed contracts.

Native mode launches a disposable REAPER profile through the shared runtime
harness and proves the production surface without promoting a preference key:

* ``list_preferences`` succeeds with an empty page (``total == 0``).
* ``get_preference`` on an unknown key returns a typed ``unknown_key`` rejection.
* ``set_preference`` returns the same typed rejection with ``dispatched: false``
  so no native setter is reached.

The rich JSONL records are route/contract evidence, not qualified preference
key evidence.  ``--synthetic`` exercises the same classifier offline and marks
its records synthetic so the native coverage gate ignores them.  ``--self-test``
also proves malformed or non-empty responses are rejected.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REAPER = os.environ.get("REAPER_EXE", "reaper")
DEFAULT_BINARY = ROOT / "target" / "release" / ("mcp-reaper.exe" if os.name == "nt" else "mcp-reaper")
ROUTE = "preference.empty_registry"
UNKNOWN_KEY = "test_only.surface_unknown"
EXIT_BLOCKED = 2


def runtime_harness():
    spec = importlib.util.spec_from_file_location(
        "preference_surface_runtime", ROOT / "scripts" / "test-runtime.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def good_responses():
    scope = {
        "instance_id": "fixture-instance",
        "session_id": "fixture-session",
        "profile_id": "fixture-profile",
        "registry_revision": "prefreg-fixture",
    }
    return (
        {
            "status": "ok",
            "scope": scope,
            "inventory_revision": "fixture-inventory",
            "offset": 0,
            "total": 0,
            "next_offset": None,
            "entries": [],
        },
        {
            "status": "rejected",
            "error": {"code": "unknown_key", "message": "The preference key is not in the registry."},
        },
        {
            "status": "rejected",
            "error": {"code": "unknown_key", "message": "The preference key is not in the registry."},
            "dispatched": False,
        },
    )


def validate_responses(list_result, get_result, set_result):
    problems = []
    if not isinstance(list_result, dict):
        problems.append("list_preferences result is not an object")
    else:
        if list_result.get("status") != "ok":
            problems.append(f"list_preferences status is {list_result.get('status')!r}, expected 'ok'")
        if list_result.get("total") != 0:
            problems.append("list_preferences total is not zero")
        if list_result.get("entries") != []:
            problems.append("list_preferences entries is not an empty list")
        if list_result.get("next_offset") is not None:
            problems.append("list_preferences next_offset is not null")
        if not isinstance(list_result.get("scope"), dict):
            problems.append("list_preferences scope is missing")
    for name, result in (("get_preference", get_result), ("set_preference", set_result)):
        if not isinstance(result, dict):
            problems.append(f"{name} result is not an object")
            continue
        if result.get("status") != "rejected":
            problems.append(f"{name} status is {result.get('status')!r}, expected 'rejected'")
        error = result.get("error")
        if not isinstance(error, dict) or error.get("code") != "unknown_key":
            problems.append(f"{name} error code is not unknown_key")
        if not isinstance(error, dict) or not isinstance(error.get("message"), str) or not error["message"]:
            problems.append(f"{name} typed error message is missing")
        if "observation" in result:
            problems.append(f"{name} returned an observation for an unknown key")
    if isinstance(set_result, dict) and set_result.get("dispatched") is not False:
        problems.append("set_preference did not declare dispatched=false")
    return problems


def records(list_result, get_result, set_result, *, synthetic):
    base = {"route": ROUTE, "synthetic": synthetic}
    return [
        {
            "tool": "list_preferences",
            "outcome": "ok",
            "status": "ok",
            "route": ROUTE,
            "total": 0,
            "entries": [],
            "next_offset": None,
            "empty_registry": True,
            "synthetic": synthetic,
        },
        {
            "tool": "get_preference",
            "outcome": "rejected",
            "status": "rejected",
            "error": {"code": "unknown_key"},
            "error_code": "unknown_key",
            **base,
        },
        {
            "tool": "set_preference",
            "outcome": "rejected",
            "status": "rejected",
            "error": {"code": "unknown_key"},
            "error_code": "unknown_key",
            "dispatched": False,
            **base,
        },
    ]


def append_records(path, values):
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as stream:
        for value in values:
            stream.write(json.dumps(value, sort_keys=True) + "\n")


def synthetic_surface(coverage):
    responses = good_responses()
    problems = validate_responses(*responses)
    if problems:
        print("Synthetic preference surface contract failed:", file=sys.stderr)
        for problem in problems:
            print("  " + problem, file=sys.stderr)
        return 1
    append_records(coverage, records(*responses, synthetic=True))
    print("Synthetic preference empty-registry route/contract checked; not native evidence.")
    return 0


def self_test():
    cases = []
    good = good_responses()
    cases.append(("good_empty_registry_surface", good, []))

    listing, get, setter = good
    cases.append((
        "non_empty_list_cannot_declare_zero_eligibility",
        (dict(listing, total=1, entries=[{"key": "fixture.key"}]), get, setter),
        ["list_preferences total is not zero", "list_preferences entries is not an empty list"],
    ))
    cases.append((
        "profile_mismatch_is_not_an_unknown_key_contract",
        (listing, {"status": "rejected", "error": {"code": "profile_mismatch", "message": "other"}}, setter),
        ["get_preference error code is not unknown_key"],
    ))
    cases.append((
        "dispatched_setter_fails_closed",
        (listing, get, {"status": "rejected", "error": {"code": "unknown_key", "message": "absent"},
                        "dispatched": True}),
        ["set_preference did not declare dispatched=false"],
    ))
    cases.append((
        "missing_typed_error_fails",
        (listing, {"status": "rejected"}, setter),
        ["get_preference error code is not unknown_key",
         "get_preference typed error message is missing"],
    ))
    failures = []
    for name, responses, expected_fragments in cases:
        problems = validate_responses(*responses)
        if not expected_fragments and problems:
            failures.append(f"{name}: unexpected problems {problems}")
        for fragment in expected_fragments:
            if not any(fragment in problem for problem in problems):
                failures.append(f"{name}: missing problem fragment {fragment!r}; got {problems}")
    if failures:
        print("Preference surface self-test failed:", file=sys.stderr)
        for failure in failures:
            print("  " + failure, file=sys.stderr)
        return 1
    print(f"Preference surface self-test passed: {len(cases)} cases")
    return 0


def native_surface(args, coverage):
    if not args.reaper:
        print("REAPER is required. Put it on PATH or pass --reaper PATH.", file=sys.stderr)
        return EXIT_BLOCKED
    reaper = shutil.which(args.reaper)
    binary = Path(args.binary).resolve()
    if reaper is None or not binary.is_file():
        print(
            "Native preference surface needs REAPER and a built mcp-reaper binary.",
            file=sys.stderr,
        )
        return EXIT_BLOCKED
    runtime = runtime_harness()
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-pref-surface-") as temporary:
        scratch = Path(temporary)
        spool = scratch / "bridge"
        with runtime.launch_host(reaper, scratch / "host", spool, grace_seconds=8):
            with runtime.client(str(binary), spool) as mcp:
                instance = runtime.until(lambda: runtime.only_instance(mcp))
                target = {"instance_id": instance["instance_id"]}

                # Preference rejections are MCP tool errors that must retain the
                # typed payload as structuredContent (MCP-00 mapping). `tool`
                # intentionally returns None for errors, so inspect the actual
                # result rather than treating the error envelope as the payload.
                def typed(name, arguments):
                    return mcp.tool_result(name, arguments).get("structuredContent")

                listing = typed("list_preferences", {"target": target})
                getter = typed("get_preference", {"target": target, "key": UNKNOWN_KEY})
                setter = typed("set_preference", {
                    "target": target,
                    "key": UNKNOWN_KEY,
                    "mode": "runtime",
                    "value": {"type": "string", "value": "surface"},
                    "expected_revision": "surface-no-observation",
                })
    problems = validate_responses(listing, getter, setter)
    if problems:
        print("Native preference empty-registry surface failed:", file=sys.stderr)
        for problem in problems:
            print("  " + problem, file=sys.stderr)
        return 1
    append_records(coverage, records(listing, getter, setter, synthetic=False))
    print(
        "Native preference empty-registry route/contract passed: "
        "list 0 entries, get/set unknown_key, set dispatched=false."
    )
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reaper", default=DEFAULT_REAPER,
                        help="REAPER executable; native mode requires it")
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY,
                        help="Built mcp-reaper executable for native mode")
    parser.add_argument("--coverage", type=Path,
                        default=Path(os.environ["MCP_REAPER_COVERAGE_FILE"])
                        if os.environ.get("MCP_REAPER_COVERAGE_FILE") else None,
                        help="Append rich route records to this JSONL file")
    parser.add_argument("--synthetic", action="store_true",
                        help="Offline synthetic contract check; records are marked synthetic")
    parser.add_argument("--self-test", action="store_true",
                        help="Offline classifier self-test; never claims native evidence")
    args, _unknown = parser.parse_known_args(argv)
    if args.self_test:
        return self_test()
    if args.synthetic:
        return synthetic_surface(args.coverage)
    return native_surface(args, args.coverage)


if __name__ == "__main__":
    raise SystemExit(main())
